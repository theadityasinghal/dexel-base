import asyncio
import logging
import datetime
import inspect
from typing import Dict, Any, List, Optional, Union, Callable, Coroutine
import discord
from config import config
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.discord_tools import resolve_guild_member
from utils.ui import COLOR_DEFAULT

logger = logging.getLogger("dexel.moderation_tools")


class PlanCommentModal(discord.ui.Modal, title="Plan Feedback & Adjustments"):
    comment_input = discord.ui.TextInput(
        label="Comments / Adjustments",
        style=discord.TextStyle.paragraph,
        placeholder="e.g. Add a #music voice channel, change Gamer role color to gold...",
        required=True,
        max_length=1500,
    )

    def __init__(self, ctx: ToolContext, plan: Any, plan_view: "ImplementationPlanView"):
        super().__init__()
        self.ctx = ctx
        self.plan = plan
        self.plan_view = plan_view

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        ai_cog = self.ctx.bot.get_cog("ai")
        if ai_cog:
            await ai_cog.handle_plan_comment(
                plan=self.plan,
                comment=self.comment_input.value,
                ctx=self.ctx,
                interaction=interaction,
            )
        else:
            await interaction.followup.send("⚠️ AI service currently unavailable.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.agent").error(f"Error in PlanCommentModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while submitting plan feedback.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while submitting plan feedback.", ephemeral=True)
        except Exception:
            pass


class ImplementationPlanView(discord.ui.View):
    """Interactive review view for comprehensive Implementation Plans."""

    def __init__(self, ctx: ToolContext, plan: Any, timeout: float = 600.0):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.plan = plan
        self.author_id = ctx.author_id
        self.reviewed = False
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who requested this plan can approve, comment, or cancel it.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self):
        if self.reviewed:
            return
        self.reviewed = True
        self.stop()
        for item in self.children:
            item.disabled = True

        # Release the channel: while a plan is "pending_review", the author's messages go to plan comments.
        try:
            if hasattr(self.plan, "status"):
                self.plan.status = "expired"
            ai_cog = self.ctx.bot.get_cog("ai") if self.ctx.bot else None
            plans = getattr(ai_cog, "active_plans", None)
            if plans is not None and plans.get(self.ctx.channel_id) is self.plan:
                plans.pop(self.ctx.channel_id, None)
        except Exception as e:
            logger.debug(f"[ImplementationPlanView] Could not release expired plan: {e}")

        timeout_embed = discord.Embed(
            title="Implementation Plan Review Expired",
            description=f"Review for **{self.plan.title}** has timed out. No changes were applied.",
            color=COLOR_DEFAULT,
        )
        if self.message:
            try:
                await self.message.edit(embed=timeout_embed, view=self, attachments=[])
            except Exception:
                pass

    @discord.ui.button(label="Approve Plan", style=discord.ButtonStyle.success, emoji="✅", custom_id="plan_approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.reviewed:
            await interaction.response.send_message("⚠️ This plan has already been reviewed.", ephemeral=True)
            return
        self.reviewed = True
        self.stop()
        for item in self.children:
            item.disabled = True

        await interaction.response.defer()

        approval_embed = discord.Embed(
            title=f"Implementation Plan Approved: {self.plan.title}",
            description="Plan approved by user. Initializing Phase 1 executable generation...",
            color=COLOR_DEFAULT,
        )
        msg = interaction.message or self.message
        if msg:
            try:
                await msg.edit(embed=approval_embed, view=self)
            except Exception:
                pass

        ai_cog = self.ctx.bot.get_cog("ai")
        if ai_cog:
            asyncio.create_task(ai_cog.handle_plan_approval(self.plan, self.ctx))

    @discord.ui.button(label="Add Comment", style=discord.ButtonStyle.primary, emoji="💬", custom_id="plan_comment")
    async def comment(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = PlanCommentModal(self.ctx, self.plan, self)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Cancel Plan", style=discord.ButtonStyle.secondary, emoji="❌", custom_id="plan_cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.reviewed:
            await interaction.response.send_message("⚠️ This plan has already been processed.", ephemeral=True)
            return
        self.reviewed = True
        self.stop()
        for item in self.children:
            item.disabled = True

        cancel_embed = discord.Embed(
            title="Implementation Plan Cancelled",
            description=f"Implementation plan **{self.plan.title}** was cancelled by user.",
            color=COLOR_DEFAULT,
        )
        try:
            msg = interaction.message or self.message
            if msg:
                await msg.edit(embed=cancel_embed, view=self, attachments=[])
            else:
                await interaction.response.send_message(embed=cancel_embed)
        except Exception:
            pass

        ai_cog = self.ctx.bot.get_cog("ai")
        if ai_cog:
            ai_cog.active_plans.pop(self.ctx.channel_id, None)


# channel_id -> {"items": [...], "at": monotonic time, "by": executor id}. Undo works for 15 minutes.
RECENT_ROLLBACK_STACKS: Dict[int, Dict[str, Any]] = {}
ROLLBACK_WINDOW_SECONDS = 15 * 60


def take_rollback_stack(channel_id: int, user_id: int, is_admin: bool) -> Optional[List[Dict[str, Any]]]:
    """The last executed plan's undo steps for this channel, if still fresh and the caller may undo them."""
    import time as _time

    for cid, entry in list(RECENT_ROLLBACK_STACKS.items()):
        if _time.monotonic() - entry.get("at", 0) > ROLLBACK_WINDOW_SECONDS:
            RECENT_ROLLBACK_STACKS.pop(cid, None)
    entry = RECENT_ROLLBACK_STACKS.get(channel_id)
    if not entry or (entry.get("by") != user_id and not is_admin):
        return None
    return entry["items"]


class UndoActionPlanView(discord.ui.View):
    """Interactive rollback view with a 15-minute validity window for executed action plans."""

    def __init__(self, ctx: ToolContext, rollback_items: List[Dict[str, Any]], timeout: float = 900.0):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.rollback_items = rollback_items
        self.author_id = ctx.author_id
        self.rolled_back = False
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the administrator who executed this action plan can roll it back.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self):
        if self.rolled_back:
            return
        self.rolled_back = True
        self.stop()
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    @discord.ui.button(label="Undo / Revert Changes", style=discord.ButtonStyle.secondary, emoji="↩️", custom_id="plan_undo_action")
    async def undo_action(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.rolled_back:
            await interaction.response.send_message("⚠️ This action plan has already been processed or rolled back.", ephemeral=True)
            return
        self.rolled_back = True
        self.stop()
        for item in self.children:
            item.disabled = True

        await interaction.response.defer()

        revert_results = []
        for r_item in reversed(self.rollback_items):
            try:
                r_func = r_item.get("rollback_func")
                if callable(r_func):
                    res = r_func()
                    if asyncio.iscoroutine(res) or inspect.iscoroutine(res):
                        await res
                    revert_results.append(f"↩️ Reverted: {r_item.get('description', 'Action')}")
                elif r_item.get("entity_type") == "channel" and self.ctx.guild:
                    ch = self.ctx.guild.get_channel(r_item.get("entity_id"))
                    if ch:
                        await ch.delete(reason=f"Action plan rollback requested by {interaction.user.display_name}")
                        revert_results.append(f"🗑️ Deleted created channel **#{r_item.get('entity_name', 'channel')}**")
                elif r_item.get("entity_type") == "role" and self.ctx.guild:
                    r = self.ctx.guild.get_role(r_item.get("entity_id"))
                    if r:
                        await r.delete(reason=f"Action plan rollback requested by {interaction.user.display_name}")
                        revert_results.append(f"🗑️ Deleted created role **@{r_item.get('entity_name', 'role')}**")
            except Exception as e:
                revert_results.append(f"⚠️ Failed to revert {r_item.get('description', 'action')}: {str(e)}")

        summary_text = "\n".join(revert_results) if revert_results else "No entities required deletion or revert."
        if len(summary_text) > 3800:
            summary_text = summary_text[:3750] + "\n• *(additional revert results truncated)*"

        rollback_embed = discord.Embed(
            title="Action Plan Rolled Back Successfully",
            description=summary_text,
            color=COLOR_DEFAULT,
        )
        rollback_embed.set_footer(text=f"Rolled back by {interaction.user.display_name}")

        # Record rollback event in conversation history for AI awareness
        try:
            ai_cog = self.ctx.bot.get_cog("ai")
            if ai_cog and hasattr(ai_cog, "chat_sessions"):
                from google.genai import types
                history_summary = (
                    "🤖 [System Notification: The user clicked 'Undo / Revert Changes'. The previous Action Plan has been rolled back with the following outcomes:\n"
                    + "\n".join(revert_results)
                    + "]"
                )
                new_turn = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=history_summary)]
                )
                ai_cog.chat_sessions[self.ctx.channel_id].append(new_turn)
        except Exception as e:
            logger.error(f"[UndoActionPlanView] Error recording rollback history: {e}", exc_info=True)

        try:
            msg = interaction.message or self.message
            if msg:
                await msg.edit(embed=rollback_embed, view=self)
            else:
                await interaction.followup.send(embed=rollback_embed)
        except (discord.NotFound, discord.HTTPException) as e:
            logger.debug(f"[UndoActionPlanView] Message/channel was deleted or unavailable during rollback edit: {e}")
        except Exception as e:
            logger.warning(f"[UndoActionPlanView] Unexpected error updating message on rollback: {e}")


class BatchActionPlanView(discord.ui.View):
    """Two-Phase interactive confirmation view for staged moderation and admin action plans."""

    def __init__(self, ctx: ToolContext, plan_state: Optional[Any] = None, phase_number: Optional[int] = None, timeout: float = 120.0):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.plan_state = plan_state
        self.phase_number = phase_number
        self.author_id = ctx.author_id
        self.executed = False
        self.message: Optional[discord.Message] = None
        self._update_button_label()

    def _update_button_label(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.custom_id == "batch_approve":
                if self.phase_number:
                    child.label = f"Execute Phase {self.phase_number}"
                else:
                    child.label = "Execute"
            elif isinstance(child, discord.ui.Button) and child.custom_id == "batch_cancel":
                child.label = "Cancel"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ You are not authorized to confirm or cancel this action plan.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self):
        if self.executed:
            return
        self.executed = True
        self.stop()
        for item in self.children:
            item.disabled = True

        timeout_embed = discord.Embed(
            title="Action Plan Expired",
            description="This staged action plan has expired after 2 minutes of inactivity. No further changes were applied.",
            color=COLOR_DEFAULT,
        )

        try:
            ai_cog = self.ctx.bot.get_cog("ai")
            if ai_cog and hasattr(ai_cog, "chat_sessions"):
                from google.genai import types
                history_summary = "🤖 [System Notification: The staged Action Plan expired after 2 minutes of inactivity and was discarded. This moderation/admin task is permanently closed; do NOT re-stage or repeat it unless explicitly instructed in a new turn.]"
                new_turn = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=history_summary)]
                )
                ai_cog.chat_sessions[self.ctx.channel_id].append(new_turn)
                if self.plan_state and hasattr(ai_cog, "active_plans"):
                    ai_cog.active_plans.pop(self.ctx.channel_id, None)
        except Exception as e:
            logger.error(f"[BatchActionPlanView] Error recording timeout history: {e}", exc_info=True)

        if self.message:
            try:
                old_embeds = list(self.message.embeds or [])
                if len(old_embeds) > 1:
                    new_embeds = old_embeds[:-1] + [timeout_embed]
                    await self.message.edit(embeds=new_embeds, view=self)
                else:
                    await self.message.edit(embed=timeout_embed, view=self)
            except Exception:
                pass

    @discord.ui.button(label="Execute", style=discord.ButtonStyle.danger, emoji="⚡", custom_id="batch_approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.executed:
            await interaction.response.send_message("⚠️ This action plan has already been executed.", ephemeral=True)
            return

        # Real-time permission & hierarchy verification at the exact moment of physical button click
        if self.ctx.guild:
            from utils.members import resolve_member

            member = interaction.user if isinstance(interaction.user, discord.Member) else await resolve_member(self.ctx.guild, interaction.user.id)
            if not member:
                await interaction.response.send_message("❌ Execution Denied: You are no longer a member of this server.", ephemeral=True)
                return

            is_admin = getattr(member.guild_permissions, "administrator", False)
            for action in self.ctx.staged_actions:
                # A step that didn't record its permission falls back to the permission of the tool that staged it.
                req_perm = action.get("required_perm") or (registry._tools.get(action.get("name", ""), {}) or {}).get("required_perm")
                if req_perm and not is_admin and not getattr(member.guild_permissions, req_perm, False):
                    await interaction.response.send_message(
                        f"❌ Execution Blocked: Your required permission '{req_perm}' is missing or has been revoked.",
                        ephemeral=True,
                    )
                    return

                target_id = action.get("target_id")
                if target_id and str(target_id).isdigit():
                    t_member = await resolve_member(self.ctx.guild, int(target_id))
                    if t_member:
                        if member != self.ctx.guild.owner and t_member.top_role >= member.top_role and t_member != member:
                            await interaction.response.send_message(
                                f"❌ Hierarchy Violation: Target **{t_member.display_name}** holds a role equal to or higher than yours.",
                                ephemeral=True,
                            )
                            return
                        if t_member.top_role >= self.ctx.guild.me.top_role and t_member != self.ctx.guild.me:
                            await interaction.response.send_message(
                                f"❌ Bot Hierarchy Violation: Target **{t_member.display_name}** holds a role equal to or higher than the bot.",
                                ephemeral=True,
                            )
                            return
                        if t_member.id == self.ctx.guild.owner_id or t_member.id == config.OWNER_ID:
                            await interaction.response.send_message(
                                "❌ Safety Block: Cannot execute moderation actions on the server owner or bot developer.",
                                ephemeral=True,
                            )
                            return

        self.executed = True
        self.stop()

        for item in self.children:
            item.disabled = True

        await interaction.response.defer()

        execution_results = []
        executed_rollback_items = []
        for action in self.ctx.staged_actions:
            try:
                res = await action["func"]()
                if isinstance(res, dict):
                    res_str = res.get("result_str", str(res))
                    execution_results.append(f"✅ {res_str}")
                    executed_rollback_items.append(res)
                else:
                    res_str = str(res)
                    execution_results.append(f"✅ {res_str}")
                    if "rollback_func" in action:
                        executed_rollback_items.append({
                            "description": action.get("description", "Action"),
                            "rollback_func": action["rollback_func"],
                        })
            except Exception as e:
                execution_results.append(f"❌ Failed: {action.get('description', 'Action')} ({str(e)})")

        if executed_rollback_items:
            import time as _time

            RECENT_ROLLBACK_STACKS[self.ctx.channel_id] = {
                "items": executed_rollback_items, "at": _time.monotonic(), "by": interaction.user.id,
            }
            if self.plan_state:
                self.plan_state.rollback_actions.extend(executed_rollback_items)

        summary_text = "\n".join(execution_results) if execution_results else "No actions were staged."
        if len(summary_text) > 3800:
            summary_text = summary_text[:3750] + f"\n• *(+{len(execution_results)} total actions executed; details truncated)*"
        exec_title = f"Action Plan (Phase {self.phase_number}) Executed" if self.phase_number else "Action Plan Executed"
        embed = discord.Embed(
            title=exec_title,
            description=summary_text,
            color=COLOR_DEFAULT,
        )
        embed.set_footer(text=f"Executed by {interaction.user.display_name} • 15m Undo Window Available")

        # Update AI chatbot history and trigger the next batch / follow-up turn
        try:
            ai_cog = self.ctx.bot.get_cog("ai")
            if ai_cog:
                from google.genai import types
                if self.plan_state:
                    phase_label = f"Phase {self.phase_number or self.plan_state.current_phase}"
                    history_summary = (
                        f"🤖 [System Notification: The user clicked 'Execute'. The staged {phase_label} Action Plan was executed with the following results:\n"
                        + "\n".join(execution_results)
                        + f"\n{phase_label} execution is complete. Do NOT re-execute or repeat these actions.]"
                    )
                else:
                    history_summary = (
                        "🤖 [System Notification: The user clicked 'Execute'. The staged Action Plan was executed with the following results:\n"
                        + "\n".join(execution_results)
                        + "\nThis task is completed and concluded. Do NOT re-execute or repeat these actions.]"
                    )
                new_turn = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=history_summary)]
                )
                if hasattr(ai_cog, "chat_sessions"):
                    ai_cog.chat_sessions[self.ctx.channel_id].append(new_turn)

                if self.plan_state:
                    self.plan_state.completed_actions.extend(execution_results)
                    self.plan_state.current_phase += 1
                    asyncio.create_task(ai_cog.run_plan_batch_turn(self.plan_state, self.ctx))
                else:
                    asyncio.create_task(ai_cog.run_followup_turn(self.ctx, executed_actions=execution_results))
        except Exception as e:
            logger.error(f"[BatchActionPlanView] Error executing plan transition / followup: {e}", exc_info=True)

        undo_view = UndoActionPlanView(self.ctx, executed_rollback_items) if executed_rollback_items else None

        try:
            msg = interaction.message or self.message
            if msg:
                old_embeds = list(msg.embeds or [])
                if len(old_embeds) > 1:
                    new_embeds = old_embeds[:-1] + [embed]
                    sent = await interaction.message.edit(embeds=new_embeds, view=undo_view)
                else:
                    sent = await interaction.message.edit(embed=embed, view=undo_view)
                if undo_view and sent:
                    undo_view.message = sent
            else:
                sent = await interaction.followup.send(embed=embed, view=undo_view)
                if undo_view and sent:
                    undo_view.message = sent
        except (discord.NotFound, discord.HTTPException) as e:
            logger.debug(f"[BatchActionPlanView] Message/channel was deleted or unavailable during approve edit: {e}")
        except Exception as e:
            logger.warning(f"[BatchActionPlanView] Unexpected error updating message on approval: {e}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id="batch_cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.executed:
            await interaction.response.send_message("⚠️ This action plan has already been executed.", ephemeral=True)
            return
        self.executed = True
        self.stop()
        for item in self.children:
            item.disabled = True

        cancel_title = f"Action Plan (Phase {self.phase_number}) Cancelled" if self.phase_number else "Action Plan Cancelled"
        embed = discord.Embed(
            title=cancel_title,
            description="The staged action plan was cancelled by the user. No changes were applied.",
            color=COLOR_DEFAULT,
        )

        try:
            ai_cog = self.ctx.bot.get_cog("ai")
            if ai_cog:
                from google.genai import types
                history_summary = "🤖 [System Notification: The user clicked 'Cancel'. The staged Action Plan was cancelled and discarded. This moderation/admin task is permanently closed; do NOT re-stage or re-attempt it without a fresh, explicit command.]"
                new_turn = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=history_summary)]
                )
                if hasattr(ai_cog, "chat_sessions"):
                    ai_cog.chat_sessions[self.ctx.channel_id].append(new_turn)

                if self.plan_state and hasattr(ai_cog, "active_plans"):
                    ai_cog.active_plans.pop(self.ctx.channel_id, None)
        except Exception as e:
            logger.error(f"[BatchActionPlanView] Error recording cancellation: {e}", exc_info=True)

        try:
            msg = interaction.message or self.message
            if msg:
                old_embeds = list(msg.embeds or [])
                if len(old_embeds) > 1:
                    new_embeds = old_embeds[:-1] + [embed]
                    await interaction.response.edit_message(embeds=new_embeds, view=self)
                else:
                    await interaction.response.edit_message(embed=embed, view=self)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except (discord.NotFound, discord.HTTPException) as e:
            logger.debug(f"[BatchActionPlanView] Message/channel was deleted or unavailable during cancel edit: {e}")
        except Exception as e:
            logger.warning(f"[BatchActionPlanView] Unexpected error updating message on cancel: {e}")



@registry.register(
    name="warn_member",
    description="Issue a formal warning to a server member by user ID, username, or mention. Requires 'moderate_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the member to warn."},
            "reason": {"type": "string", "description": "The reason for the warning."},
        },
        "required": ["user_id", "reason"],
    },
    required_perm="moderate_members",
    category="moderation",
    subagent="moderation",
)
async def warn_member(ctx: ToolContext, user_id: Union[int, str], reason: str) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Moderation actions can only be executed within a Discord server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    if member.top_role >= ctx.guild.me.top_role:
        return {"error": f"Cannot warn {member.display_name}: Their top role ({member.top_role.name}) is higher than or equal to the bot's role."}

    if member.id == ctx.guild.owner_id or member.id == config.OWNER_ID:
        return {"error": "Cannot warn the server owner or bot developer."}

    async def _execute_warn():
        notified = False
        try:
            embed = discord.Embed(
                title="You have been Warned",
                description=f"A moderation warning was issued against your account in **{ctx.guild.name}**.",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Server", value=ctx.guild.name, inline=True)
            embed.add_field(name="Action", value="Warned", inline=True)
            embed.add_field(name="Reason", value=reason, inline=False)
            if ctx.guild.icon:
                embed.set_thumbnail(url=ctx.guild.icon.url)
            await member.send(embed=embed)
            notified = True
        except Exception:
            pass

        if ctx.db:
            await ctx.db.add_mod_log(
                guild_id=ctx.guild.id,
                target_id=member.id,
                moderator_id=ctx.author_id,
                action_type="WARN",
                reason=f"Dexel AI: {reason}",
            )
        return f"Warned **{member.display_name}** (`{member.id}`) [DM: {notified}] — *Reason:* {reason}"

    ctx.staged_actions.append({
        "name": "warn",
        "action_type": "⚠️ Warn Member",
        "target_name": member.display_name,
        "target_id": member.id,
        "required_perm": "moderate_members",
        "reason": reason,
        "description": f"Warn {member.display_name} ({member.id})",
        "impact_details": f"Issues a formal warning and mod log for {member.display_name}.",
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)",
        "func": _execute_warn,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "warn",
        "target": member.display_name,
        "target_id": member.id,
        "reason": reason,
        "instruction": f"Warning for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


def build_staged_actions_embed(ctx: ToolContext) -> discord.Embed:
    """Builds a dedicated action plan embed explicitly listing all staged actions and Dry-Run impact metrics requiring user approval."""
    actions = getattr(ctx, "staged_actions", [])
    count = len(actions)
    if not actions:
        return discord.Embed(
            title="Action Plan — No Staged Actions",
            description="No actions are currently staged for execution.",
            color=COLOR_DEFAULT,
        )

    title_text = f"Action Plan — Confirmation Required ({count} Action{'s' if count != 1 else ''})"[:250]
    embed = discord.Embed(
        title=title_text,
        description="The following staged action(s) require manual confirmation before being executed on the server:",
        color=COLOR_DEFAULT,
    )

    MAX_EMBED_CHARS = 5200
    MAX_FIELDS = 20
    footer_text = "Click 'Execute' below to proceed or 'Cancel' to discard."

    for idx, act in enumerate(actions, start=1):
        action_name = str(act.get("action_type", act.get("name", "Action").title()))[:80]
        target_name = str(act.get("target_name", act.get("target_id", "Unknown")))[:50]
        target_id = act.get("target_id", "N/A")
        reason = str(act.get("reason", "No reason provided"))[:150]
        impact = str(act.get("impact_details"))[:150] if act.get("impact_details") else None
        hierarchy = str(act.get("hierarchy_check"))[:100] if act.get("hierarchy_check") else None

        val_lines = [
            f"• **Target**: `{target_name}` (<@{target_id}>)" if str(target_id).isdigit() else f"• **Target**: `{target_name}`",
            f"• **Reason**: {reason}",
        ]
        if impact:
            val_lines.append(f"• **Impact**: {impact}")
        if hierarchy:
            val_lines.append(f"• **Safety Check**: {hierarchy}")

        field_name = f"{idx}. {action_name}"[:250]
        field_value = "\n".join(val_lines)[:1000]

        # Check if adding this field exceeds our budget or max fields
        projected_len = len(embed) + len(field_name) + len(field_value) + len(footer_text) + 200
        if len(embed.fields) >= MAX_FIELDS or projected_len > MAX_EMBED_CHARS:
            remaining = count - idx + 1
            embed.add_field(
                name="Additional Staged Actions",
                value=f"• ... and **{remaining}** more staged action(s) will be executed on confirmation.",
                inline=False,
            )
            break

        embed.add_field(
            name=field_name,
            value=field_value,
            inline=False,
        )

    embed.set_footer(text=footer_text)
    return embed


@registry.register(
    name="kick_member",
    description="Kick a member from the server by user ID, username, or mention. Requires 'kick_members' permission. Stages the kick into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the member to kick."},
            "reason": {"type": "string", "description": "The reason for kicking the member."},
        },
        "required": ["user_id", "reason"],
    },
    required_perm="kick_members",
    category="moderation",
    subagent="moderation",
)
async def kick_member(ctx: ToolContext, user_id: Union[int, str], reason: str) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Kick action can only be executed within a Discord server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    if member.top_role >= ctx.guild.me.top_role:
        return {"error": f"Cannot kick {member.display_name}: Their top role ({member.top_role.name}) is higher than or equal to the bot's role."}

    if member.id == ctx.guild.owner_id or member.id == config.OWNER_ID:
        return {"error": "Cannot kick the server owner or bot developer."}

    async def _execute_kick():
        await member.kick(reason=f"Dexel AI by {ctx.author.display_name}: {reason}")
        if ctx.db:
            await ctx.db.add_mod_log(
                guild_id=ctx.guild.id,
                target_id=member.id,
                moderator_id=ctx.author_id,
                action_type="KICK",
                reason=reason,
            )
        return f"Kicked **{member.display_name}** (`{member.id}`) — *Reason:* {reason}"

    ctx.staged_actions.append({
        "name": "kick",
        "action_type": "👢 Kick Member",
        "target_name": member.display_name,
        "target_id": member.id,
        "required_perm": "kick_members",
        "reason": reason,
        "description": f"Kick {member.display_name} ({member.id})",
        "impact_details": f"User will be removed from the server (Top role: {member.top_role.name}).",
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)",
        "func": _execute_kick,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "kick",
        "target": member.display_name,
        "target_id": member.id,
        "reason": reason,
        "instruction": f"Kick action for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="ban_member",
    description="Ban a member or user ID from the server with optional reason and delete message days. Requires 'ban_members' permission. Stages the ban into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the user to ban."},
            "reason": {"type": "string", "description": "The reason for the ban."},
            "delete_message_days": {"type": "integer", "description": "Days of message history to delete (0 to 7, default 0)."},
        },
        "required": ["user_id", "reason"],
    },
    required_perm="ban_members",
    category="moderation",
    subagent="moderation",
)
async def ban_member(
    ctx: ToolContext,
    user_id: Union[int, str],
    reason: str,
    delete_message_days: int = 0,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Ban action can only be executed within a Discord server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    target_id = member.id if member else None

    if not target_id:
        clean_digits = "".join(filter(str.isdigit, str(user_id)))
        if clean_digits:
            target_id = int(clean_digits)

    if not target_id:
        return {"error": f"Could not find or resolve user '{user_id}'."}

    if member:
        if member.top_role >= ctx.guild.me.top_role:
            return {"error": f"Cannot ban {member.display_name}: Their top role ({member.top_role.name}) is higher than or equal to the bot's role."}
        if member.id == ctx.guild.owner_id or member.id == config.OWNER_ID:
            return {"error": "Cannot ban the server owner or bot developer."}

    if target_id == config.OWNER_ID:
        return {"error": "Cannot ban the bot developer."}

    delete_secs = min(max(0, delete_message_days), 7) * 86400

    async def _execute_ban():
        user_obj = member or discord.Object(id=target_id)
        await ctx.guild.ban(user_obj, reason=f"Dexel AI by {ctx.author.display_name}: {reason}", delete_message_seconds=delete_secs)
        if ctx.db:
            await ctx.db.add_mod_log(
                guild_id=ctx.guild.id,
                target_id=target_id,
                moderator_id=ctx.author_id,
                action_type="BAN",
                reason=reason,
            )
        target_name = member.display_name if member else str(target_id)
        return f"Banned **{target_name}** (`{target_id}`) — *Reason:* {reason}"

    target_display = member.display_name if member else str(target_id)
    impact_str = (
        f"User will be permanently banned from server (Top role: {member.top_role.name}, {delete_message_days}d messages purged)."
        if member
        else f"User ID `{target_id}` will be permanently banned from the server."
    )

    ctx.staged_actions.append({
        "name": "ban",
        "action_type": "🔨 Ban User",
        "target_name": target_display,
        "target_id": target_id,
        "required_perm": "ban_members",
        "reason": reason,
        "description": f"Ban user {target_display} ({target_id})",
        "impact_details": impact_str,
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)" if member else "User not in server",
        "func": _execute_ban,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "ban",
        "target_id": target_id,
        "reason": reason,
        "instruction": f"Ban action for user `{target_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="timeout_member",
    description="Timeout / mute a server member for a specified duration in minutes by user ID, username, or mention. Requires 'moderate_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the member to timeout."},
            "minutes": {"type": "integer", "description": "Timeout duration in minutes (1 to 40320)."},
            "reason": {"type": "string", "description": "The reason for the timeout."},
        },
        "required": ["user_id", "minutes", "reason"],
    },
    required_perm="moderate_members",
    category="moderation",
    subagent="moderation",
)
async def timeout_member(ctx: ToolContext, user_id: Union[int, str], minutes: int, reason: str) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Moderation actions can only be executed within a Discord server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    if member.top_role >= ctx.guild.me.top_role:
        return {"error": f"Cannot timeout {member.display_name}: Their top role ({member.top_role.name}) is higher than or equal to the bot's role."}

    if member.id == ctx.guild.owner_id or member.id == config.OWNER_ID:
        return {"error": "Cannot timeout the server owner or bot developer."}

    until = discord.utils.utcnow() + datetime.timedelta(minutes=minutes)
    async def _execute_timeout():
        await member.timeout(until, reason=f"Dexel AI by {ctx.author.display_name}: {reason}")
        if ctx.db:
            await ctx.db.add_mod_log(
                guild_id=ctx.guild.id,
                target_id=member.id,
                moderator_id=ctx.author_id,
                action_type="TIMEOUT",
                reason=reason,
                duration_seconds=minutes * 60,
            )
        return {
            "result_str": f"Timed out **{member.display_name}** (`{member.id}`) for {minutes}m — *Reason:* {reason}",
            "description": f"Timeout {member.display_name} for {minutes}m",
            "rollback_func": lambda: member.timeout(None, reason="Action plan rollback by admin"),
        }

    ctx.staged_actions.append({
        "name": "timeout",
        "action_type": f"⏱️ Timeout Member ({minutes}m)",
        "target_name": member.display_name,
        "target_id": member.id,
        "required_perm": "moderate_members",
        "reason": reason,
        "description": f"Timeout {member.display_name} for {minutes}m",
        "impact_details": f"User will be muted and restricted from sending messages for {minutes} minutes.",
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)",
        "func": _execute_timeout,
    })
    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "timeout",
        "target": member.display_name,
        "minutes": minutes,
        "reason": reason,
        "instruction": f"Timeout for {member.display_name} ({minutes}m) is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="unban_member",
    description="Unban a previously banned user from the server by user ID. Requires 'ban_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID to unban."},
            "reason": {"type": "string", "description": "Reason for unbanning."},
        },
        "required": ["user_id"],
    },
    required_perm="ban_members",
    category="moderation",
    subagent="moderation",
)
async def unban_member(ctx: ToolContext, user_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Unban can only be executed in a server."}

    clean_digits = "".join(filter(str.isdigit, str(user_id)))
    if not clean_digits:
        return {"error": f"Invalid User ID '{user_id}'."}
    target_id = int(clean_digits)

    mod_reason = reason or "Unbanned via Dexel AI"
    async def _execute_unban():
        user_obj = discord.Object(id=target_id)
        await ctx.guild.unban(user_obj, reason=f"Dexel AI by {ctx.author.display_name}: {mod_reason}")
        if ctx.db:
            await ctx.db.add_mod_log(
                guild_id=ctx.guild.id,
                target_id=target_id,
                moderator_id=ctx.author_id,
                action_type="UNBAN",
                reason=mod_reason,
            )
        return f"Unbanned user ID `{target_id}`."

    ctx.staged_actions.append({
        "name": "unban",
        "action_type": "🔓 Unban User",
        "target_name": f"User ID {target_id}",
        "target_id": target_id,
        "required_perm": "ban_members",
        "reason": mod_reason,
        "description": f"Unban user `{target_id}`",
        "impact_details": f"Lifts server ban on user ID `{target_id}`, allowing them to rejoin.",
        "hierarchy_check": "Passed",
        "func": _execute_unban,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "unban",
        "target_id": target_id,
        "reason": mod_reason,
        "instruction": f"Unbanning user `{target_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="untimeout_member",
    description="Remove an active timeout/mute from a server member. Requires 'moderate_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The Discord User ID, username, or mention of the member."},
            "reason": {"type": "string", "description": "Reason for removing the timeout."},
        },
        "required": ["user_id"],
    },
    required_perm="moderate_members",
    category="moderation",
    subagent="moderation",
)
async def untimeout_member(ctx: ToolContext, user_id: Union[int, str], reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Moderation actions can only be executed in a server."}

    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    mod_reason = reason or "Timeout lifted via Dexel AI"
    async def _execute_untimeout():
        await member.timeout(None, reason=f"Dexel AI by {ctx.author.display_name}: {mod_reason}")
        if ctx.db:
            await ctx.db.add_mod_log(
                guild_id=ctx.guild.id,
                target_id=member.id,
                moderator_id=ctx.author_id,
                action_type="UNTIMEOUT",
                reason=mod_reason,
            )
        return f"Removed timeout from **{member.display_name}** (`{member.id}`)."

    ctx.staged_actions.append({
        "name": "untimeout",
        "action_type": "🔓 Remove Timeout",
        "target_name": member.display_name,
        "target_id": member.id,
        "required_perm": "moderate_members",
        "reason": mod_reason,
        "description": f"Remove timeout for {member.display_name}",
        "impact_details": f"Restores messaging and voice communication abilities for {member.display_name}.",
        "hierarchy_check": "Passed (Lower than Dexel Bot top role)",
        "func": _execute_untimeout,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "untimeout",
        "target": member.display_name,
        "target_id": member.id,
        "instruction": f"Removing timeout for {member.display_name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="lock_channel",
    description="Lockdown a text channel so regular members cannot send messages during an emergency or raid. Requires 'manage_channels' permission. Stages the lockdown into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "Channel ID to lock. If omitted, locks the current channel."},
            "reason": {"type": "string", "description": "The reason for the channel lockdown."},
        },
    },
    required_perm="manage_channels",
    category="moderation",
    subagent="moderation",
)
async def lock_channel(ctx: ToolContext, channel_id: Optional[int] = None, reason: Optional[str] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    target_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_id)
    if not channel:
        return {"error": f"Channel `{target_id}` not found."}

    mod_reason = reason or f"Channel lockdown initiated via Dexel AI by {ctx.author.display_name}"
    everyone_role = ctx.guild.default_role

    async def _execute_lock():
        await channel.set_permissions(everyone_role, send_messages=False, reason=mod_reason)
        return f"🔒 Locked #{channel.name} (<#{channel.id}>). Regular members cannot send messages."

    ctx.staged_actions.append({
        "name": "lock_channel",
        "action_type": "🔒 Lock Channel",
        "target_name": f"#{channel.name}",
        "target_id": channel.id,
        "required_perm": "manage_channels",
        "reason": mod_reason,
        "description": f"Lock channel #{channel.name}",
        "impact_details": f"Revokes send message permissions for @everyone in #{channel.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_lock,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "lock_channel",
        "channel_name": channel.name,
        "instruction": f"Channel lockdown for #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="unlock_channel",
    description="Unlock a previously locked text channel, restoring member message sending permissions. Requires 'manage_channels' permission. Stages the unlock into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "Channel ID to unlock. If omitted, unlocks the current channel."},
        },
    },
    required_perm="manage_channels",
    category="moderation",
    subagent="moderation",
)
async def unlock_channel(ctx: ToolContext, channel_id: Optional[int] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Channel management can only be performed in a server."}

    target_id = channel_id or ctx.channel_id
    channel = ctx.guild.get_channel(target_id)
    if not channel:
        return {"error": f"Channel `{target_id}` not found."}

    everyone_role = ctx.guild.default_role

    async def _execute_unlock():
        await channel.set_permissions(everyone_role, send_messages=None, reason=f"Channel unlocked by {ctx.author.display_name}")
        return f"🔓 Unlocked #{channel.name} (<#{channel.id}>). Message sending permissions restored."

    ctx.staged_actions.append({
        "name": "unlock_channel",
        "action_type": "🔓 Unlock Channel",
        "target_name": f"#{channel.name}",
        "target_id": channel.id,
        "required_perm": "manage_channels",
        "reason": "Channel unlock requested",
        "description": f"Unlock channel #{channel.name}",
        "impact_details": f"Restores default message sending permissions in #{channel.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_unlock,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "unlock_channel",
        "channel_name": channel.name,
        "instruction": f"Unlocking #{channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="get_member_mod_logs",
    description="Retrieve moderation infractions and log history for a specific server member (bans, kicks, timeouts, warnings). Requires 'moderate_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "Discord User ID, username, or mention of the member."},
            "limit": {"type": "integer", "description": "Number of recent logs to fetch (1 to 10, default 5)."},
        },
        "required": ["user_id"],
    },
    required_perm="moderate_members",
    category="moderation",
    subagent="moderation",
)
async def get_member_mod_logs(ctx: ToolContext, user_id: Union[int, str], limit: int = 5) -> Dict[str, Any]:
    if not ctx.guild or not ctx.db:
        return {"error": "Moderation logs are only available inside a server with database active."}

    member = await resolve_guild_member(ctx.guild, user_id)
    clean_digits = "".join(filter(str.isdigit, str(user_id)))
    target_id = member.id if member else (int(clean_digits) if clean_digits else None)

    if not target_id:
        return {"error": f"Could not resolve user '{user_id}'."}

    clamped_limit = min(max(1, limit), 10)
    logs = await ctx.db.get_mod_logs(guild_id=ctx.guild.id, target_id=target_id, limit=clamped_limit)

    if not logs:
        return {
            "user_id": target_id,
            "total_infractions": 0,
            "logs": [],
            "message": "No moderation history recorded for this user in this server.",
        }

    formatted = []
    for r in logs:
        formatted.append({
            "action": r["action_type"],
            "moderator_id": r["moderator_id"],
            "reason": r["reason"] or "None",
            "timestamp": r["created_at"].strftime("%Y-%m-%d %H:%M:%S UTC") if r.get("created_at") else "Unknown",
        })

    return {
        "user_id": target_id,
        "username": member.display_name if member else "Unknown",
        "total_infractions": len(logs),
        "recent_logs": formatted,
    }


@registry.register(
    name="purge_messages",
    description="Bulk delete a specified number of recent messages in the current channel. Requires 'manage_messages' permission. Stages the deletion into an Action Plan requiring user approval.",
    parameters={
        "type": "object",
        "properties": {
            "count": {"type": "integer", "description": "Number of messages to delete (1 to 50)."}
        },
        "required": ["count"],
    },
    required_perm="manage_messages",
    category="moderation",
    subagent="moderation",
)
async def purge_messages(ctx: ToolContext, count: int) -> Dict[str, Any]:
    if not ctx.guild or not hasattr(ctx.channel, "purge"):
        return {"error": "Purge is only available in server text channels."}

    clamped_count = min(max(1, count), 50)

    async def _execute_purge():
        deleted = await ctx.channel.purge(limit=clamped_count)
        return f"Purged **{len(deleted)}** message(s) from #{ctx.channel.name}."

    ctx.staged_actions.append({
        "name": "purge_messages",
        "action_type": "🧹 Purge Channel Messages",
        "target_name": f"#{ctx.channel.name}",
        "target_id": ctx.channel.id,
        "required_perm": "manage_messages",
        "reason": f"Purge {clamped_count} messages",
        "description": f"Purge up to {clamped_count} messages in #{ctx.channel.name}",
        "impact_details": f"Permanently deletes up to {clamped_count} recent message(s) in this channel.",
        "hierarchy_check": "Passed",
        "func": _execute_purge,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "purge_messages",
        "count": clamped_count,
        "instruction": f"Purging {clamped_count} messages in #{ctx.channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="set_channel_slowmode",
    description="Change the slowmode delay in seconds for the current channel. Requires 'manage_channels' permission.",
    parameters={
        "type": "object",
        "properties": {
            "seconds": {"type": "integer", "description": "Slowmode delay in seconds (0 to 21600). Set to 0 to disable."}
        },
        "required": ["seconds"],
    },
    required_perm="manage_channels",
    category="moderation",
    subagent="moderation",
)
async def set_channel_slowmode(ctx: ToolContext, seconds: int) -> Dict[str, Any]:
    if not ctx.guild or not hasattr(ctx.channel, "edit"):
        return {"error": "Slowmode can only be modified in server text channels."}

    clamped_sec = min(max(0, seconds), 21600)
    async def _execute_slowmode():
        await ctx.channel.edit(slowmode_delay=clamped_sec)
        return f"Disabled slowmode for #{ctx.channel.name}." if clamped_sec == 0 else f"Set slowmode for #{ctx.channel.name} to {clamped_sec} seconds."

    ctx.staged_actions.append({
        "name": "slowmode",
        "action_type": "⏱️ Set Slowmode",
        "target_name": f"#{ctx.channel.name}",
        "target_id": ctx.channel.id,
        "required_perm": "manage_channels",
        "reason": f"Set slowmode to {clamped_sec}s",
        "description": f"Set slowmode to {clamped_sec}s in #{ctx.channel.name}",
        "impact_details": f"Enforces {clamped_sec}s delay between messages for regular members in #{ctx.channel.name}." if clamped_sec > 0 else f"Removes message delay in #{ctx.channel.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_slowmode,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "slowmode",
        "channel_name": ctx.channel.name,
        "seconds": clamped_sec,
        "instruction": f"Setting slowmode to {clamped_sec}s in #{ctx.channel.name} is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="nuke_channel",
    description="Clone and recreate the current channel to wipe all chat history. Preserves settings, topic, permissions, and position. Requires 'manage_channels' permission. Stages into an Action Plan requiring user confirmation.",
    parameters={
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Reason for nuking the channel."},
            "preserve_pins": {"type": "boolean", "description": "Whether to preserve pinned messages (default: false)."},
        },
        "required": [],
    },
    required_perm="manage_channels",
    category="moderation",
    subagent="moderation",
)
async def nuke_channel(ctx: ToolContext, reason: Optional[str] = None, preserve_pins: bool = False) -> Dict[str, Any]:
    if not ctx.guild or not hasattr(ctx.channel, "clone"):
        return {"error": "Nuke is only available in server text channels."}

    channel = ctx.channel
    mod_reason = reason or "No reason provided."

    async def _execute_nuke():
        orig_name = channel.name
        orig_position = channel.position
        pinned_messages = []
        if preserve_pins:
            try:
                pinned_messages = await channel.pins()
            except Exception:
                pass

        audit_reason = f"Channel Nuked via AI Agent by {ctx.author} ({ctx.author.id}): {mod_reason}"
        new_channel = await channel.clone(name=orig_name, reason=audit_reason)
        try:
            await new_channel.edit(position=orig_position, reason=audit_reason)
        except Exception:
            pass

        await channel.delete(reason=audit_reason)

        if preserve_pins and pinned_messages:
            for pin_msg in reversed(pinned_messages):
                try:
                    embed = discord.Embed(
                        description=pin_msg.content or "*No text content*",
                        color=COLOR_DEFAULT,
                        timestamp=pin_msg.created_at,
                    )
                    embed.set_author(name=f"Pinned Message by {pin_msg.author.display_name}", icon_url=pin_msg.author.display_avatar.url)
                    reposted = await new_channel.send(embed=embed)
                    await reposted.pin(reason="Preserved pinned message from channel nuke")
                except Exception:
                    pass

        try:
            embed = discord.Embed(
                title="💣 Channel Nuked",
                description=f"This channel was nuked and reset via Dexel AI Agent (Commanded by {ctx.author.mention}).",
                color=COLOR_DEFAULT,
            )
            embed.add_field(name="Moderator", value=ctx.author.mention, inline=True)
            embed.add_field(name="Reason", value=mod_reason, inline=False)
            embed.set_image(url="https://media.giphy.com/media/HhTXt43pk1I1W/giphy.gif")
            await new_channel.send(embed=embed)
        except Exception:
            pass

        return f"Successfully nuked and recreated #{orig_name}."

    ctx.staged_actions.append({
        "name": "nuke_channel",
        "action_type": "💣 Nuke Channel",
        "target_name": f"#{channel.name}",
        "target_id": channel.id,
        "required_perm": "manage_channels",
        "reason": mod_reason,
        "description": f"Wipe and recreate #{channel.name}",
        "impact_details": f"Permanently deletes all messages in #{channel.name} and clones a fresh channel with identical permissions and settings.",
        "hierarchy_check": "Passed",
        "func": _execute_nuke,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "nuke_channel",
        "channel_name": channel.name,
        "instruction": f"Nuking channel #{channel.name} is staged in the Action Plan. Summarize staged actions and wait for user confirmation.",
    }


# ==========================================
# ADVANCED MEMBER & MESSAGE CONTROL TOOLS
# ==========================================

@registry.register(
    name="edit_member",
    description="Edit a member's server profile attributes: nickname, server mute, server deafen, or voice channel. Requires 'manage_nicknames' or 'moderate_members' permission. Enforces role hierarchy checks.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "The user ID, mention, or username of the member to edit."},
            "nickname": {"type": "string", "description": "New server nickname for the member. Set to '' (empty string) to clear nickname."},
            "mute": {"type": "boolean", "description": "Server mute in voice channels."},
            "deafen": {"type": "boolean", "description": "Server deafen in voice channels."},
            "voice_channel_id": {"type": "integer", "description": "Channel ID to move the member to (member must be connected to voice)."},
            "reason": {"type": "string", "description": "Audit log reason for editing the member."},
        },
        "required": ["user_id"],
    },
    required_perm="manage_nicknames",
    category="moderation",
    subagent="moderation",
)
async def edit_member(
    ctx: ToolContext,
    user_id: Union[int, str],
    nickname: Optional[str] = None,
    mute: Optional[bool] = None,
    deafen: Optional[bool] = None,
    voice_channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Member editing can only be performed in a server."}

    from utils.agent.tools.discord_tools import resolve_guild_member
    member = await resolve_guild_member(ctx.guild, user_id)
    if not member:
        return {"error": f"Member '{user_id}' was not found in this server."}

    # Hierarchy validation
    if ctx.author != ctx.guild.owner and member.top_role >= ctx.author.top_role:
        return {"error": f"You cannot edit member '{member.display_name}' who holds a role higher than or equal to yours."}

    if member.id == ctx.guild.owner_id or member.id == config.OWNER_ID:
        return {"error": "Cannot edit the server owner or bot developer."}

    if member.top_role >= ctx.guild.me.top_role and member != ctx.guild.me:
        return {"error": f"Dexel cannot edit member '{member.display_name}' who holds a role higher than or equal to the bot."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Member profile edit requested'}"
    changes: Dict[str, Any] = {}

    if nickname is not None:
        if not ctx.guild.me.guild_permissions.manage_nicknames:
            return {"error": "Dexel lacks the 'Manage Nicknames' permission."}
        changes["nick"] = nickname.strip() if nickname.strip() else None

    if mute is not None:
        if not ctx.guild.me.guild_permissions.mute_members:
            return {"error": "Dexel lacks the 'Mute Members' permission."}
        changes["mute"] = mute

    if deafen is not None:
        if not ctx.guild.me.guild_permissions.deafen_members:
            return {"error": "Dexel lacks the 'Deafen Members' permission."}
        changes["deafen"] = deafen

    if voice_channel_id is not None:
        if not ctx.guild.me.guild_permissions.move_members:
            return {"error": "Dexel lacks the 'Move Members' permission."}
        vc = ctx.guild.get_channel(voice_channel_id)
        if not vc or not isinstance(vc, (discord.VoiceChannel, discord.StageChannel)):
            return {"error": f"Voice channel ID {voice_channel_id} not found."}
        changes["voice_channel"] = vc

    if not changes:
        return {"error": "No modifications specified for the member."}

    desc_changes_plan = []
    for k, v in changes.items():
        if k == "voice_channel":
            desc_changes_plan.append(f"voice_channel=#{v.name}")
        else:
            desc_changes_plan.append(f"{k}={v}")

    async def _execute_edit_member():
        await member.edit(reason=mod_reason, **changes)
        return f"Updated **{member.display_name}**: {', '.join(desc_changes_plan)}."

    ctx.staged_actions.append({
        "name": "edit_member",
        "action_type": "👤 Edit Member Profile",
        "target_name": member.display_name,
        "target_id": member.id,
        "required_perm": "manage_nicknames",
        "reason": reason or "Member profile edit requested",
        "description": f"Edit profile for {member.display_name}",
        "impact_details": f"Modifications: {', '.join(desc_changes_plan)}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_member,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_member",
        "member": member.display_name,
        "changes": desc_changes_plan,
        "instruction": f"Profile edits for {member.display_name} are staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="list_server_bans",
    description="Fetch the list of banned users in the server with ban reasons. Requires 'ban_members' permission.",
    parameters={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "description": "Maximum number of bans to return (default 20, max 100)."},
            "query": {"type": "string", "description": "Optional search term to filter banned usernames or IDs."},
        },
    },
    required_perm="ban_members",
    category="moderation",
    subagent="moderation",
)
async def list_server_bans(
    ctx: ToolContext,
    limit: int = 20,
    query: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Ban list can only be fetched in a server."}

    if not ctx.guild.me.guild_permissions.ban_members:
        return {"error": "Dexel lacks the 'Ban Members' permission."}

    clamped_limit = min(max(1, limit), 100)
    banned_list = []
    search_q = query.lower().strip() if query else None

    try:
        async for ban_entry in ctx.guild.bans(limit=1000):
            if len(banned_list) >= clamped_limit:
                break

            user = ban_entry.user
            reason = ban_entry.reason or "No reason specified"

            if search_q:
                if search_q not in user.name.lower() and search_q not in str(user.id) and search_q not in reason.lower():
                    continue

            banned_list.append({
                "username": user.name,
                "user_id": user.id,
                "discriminator": user.discriminator,
                "reason": reason,
            })

        return {
            "server": ctx.guild.name,
            "total_fetched": len(banned_list),
            "bans": banned_list,
        }
    except Exception as e:
        return {"error": f"Failed to fetch ban list: {str(e)}"}


@registry.register(
    name="delete_message",
    description="Delete a specific message from a channel by message ID. Requires 'manage_messages' permission.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The exact ID of the message to delete."},
            "channel_id": {"type": "integer", "description": "Channel ID containing the message. If omitted, uses current channel."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the message."},
        },
        "required": ["message_id"],
    },
    required_perm="manage_messages",
    category="moderation",
    subagent="moderation",
)
async def delete_message(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found or is not a text channel."}

    if ctx.guild and not ctx.guild.me.guild_permissions.manage_messages:
        return {"error": "Dexel lacks the 'Manage Messages' permission."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Single message deletion'}"

    async def _execute_delete_msg():
        msg = await channel.fetch_message(message_id)
        await msg.delete(reason=mod_reason)
        return f"Deleted message `{message_id}` by {msg.author.display_name} in #{getattr(channel, 'name', 'channel')}."

    ctx.staged_actions.append({
        "name": "delete_message",
        "action_type": "🗑️ Delete Message",
        "target_name": f"Message {message_id}",
        "target_id": message_id,
        "required_perm": "manage_messages",
        "reason": reason or "Message deletion requested",
        "description": f"Delete message `{message_id}` in #{getattr(channel, 'name', 'channel')}",
        "impact_details": f"Permanently deletes message ID `{message_id}` from #{getattr(channel, 'name', 'channel')}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_msg,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_message",
        "message_id": message_id,
        "instruction": f"Deleting message `{message_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="pin_message",
    description="Pin a message to a channel. Requires 'manage_messages' permission.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message to pin."},
            "channel_id": {"type": "integer", "description": "Channel ID containing the message. If omitted, uses current channel."},
            "reason": {"type": "string", "description": "Audit log reason for pinning the message."},
        },
        "required": ["message_id"],
    },
    required_perm="manage_messages",
    category="moderation",
    subagent="moderation",
)
async def pin_message(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found or is not a text channel."}

    if ctx.guild and not ctx.guild.me.guild_permissions.manage_messages:
        return {"error": "Dexel lacks the 'Manage Messages' permission."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Message pinned'}"

    async def _execute_pin_msg():
        msg = await channel.fetch_message(message_id)
        if not msg.pinned:
            await msg.pin(reason=mod_reason)
        return f"Pinned message `{message_id}` by {msg.author.display_name} in #{getattr(channel, 'name', 'channel')}."

    ctx.staged_actions.append({
        "name": "pin_message",
        "action_type": "📌 Pin Message",
        "target_name": f"Message {message_id}",
        "target_id": message_id,
        "required_perm": "manage_messages",
        "reason": reason or "Message pinned",
        "description": f"Pin message `{message_id}` in #{getattr(channel, 'name', 'channel')}",
        "impact_details": f"Pins message ID `{message_id}` to #{getattr(channel, 'name', 'channel')}.",
        "hierarchy_check": "Passed",
        "func": _execute_pin_msg,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "pin_message",
        "message_id": message_id,
        "instruction": f"Pinning message `{message_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="unpin_message",
    description="Unpin a pinned message from a channel. Requires 'manage_messages' permission.",
    parameters={
        "type": "object",
        "properties": {
            "message_id": {"type": "integer", "description": "The ID of the message to unpin."},
            "channel_id": {"type": "integer", "description": "Channel ID containing the message. If omitted, uses current channel."},
            "reason": {"type": "string", "description": "Audit log reason for unpinning the message."},
        },
        "required": ["message_id"],
    },
    required_perm="manage_messages",
    category="moderation",
    subagent="moderation",
)
async def unpin_message(
    ctx: ToolContext,
    message_id: int,
    channel_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    target_channel_id = channel_id or ctx.channel_id
    if not ctx.guild:
        channel = ctx.channel
    else:
        channel = ctx.guild.get_channel(target_channel_id)

    if not channel or not hasattr(channel, "fetch_message"):
        return {"error": f"Channel ID {target_channel_id} was not found or is not a text channel."}

    if ctx.guild and not ctx.guild.me.guild_permissions.manage_messages:
        return {"error": "Dexel lacks the 'Manage Messages' permission."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Message unpinned'}"

    async def _execute_unpin_msg():
        msg = await channel.fetch_message(message_id)
        if msg.pinned:
            await msg.unpin(reason=mod_reason)
        return f"Unpinned message `{message_id}` in #{getattr(channel, 'name', 'channel')}."

    ctx.staged_actions.append({
        "name": "unpin_message",
        "action_type": "📌 Unpin Message",
        "target_name": f"Message {message_id}",
        "target_id": message_id,
        "required_perm": "manage_messages",
        "reason": reason or "Message unpinned",
        "description": f"Unpin message `{message_id}` in #{getattr(channel, 'name', 'channel')}",
        "impact_details": f"Unpins message ID `{message_id}` in #{getattr(channel, 'name', 'channel')}.",
        "hierarchy_check": "Passed",
        "func": _execute_unpin_msg,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "unpin_message",
        "message_id": message_id,
        "instruction": f"Unpinning message `{message_id}` is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


