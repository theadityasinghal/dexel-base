"""
cogs/giveaways/giveaway.py — Giveaways: commands, the draw engine, and the background loop.

The cog is also the service layer: launch, pause, resume, end, cancel and reroll all live here so the
slash commands and the panels behave the same.
Who may do what comes from resources/permissions.json (utils/permissions.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.giveaways import logic
from cogs.giveaways import giveaway_ui as ui
from cogs.giveaways.giveaway_ui import (
    PERSISTENT_ITEMS,
    SPLIT_ART_KIND,
    EntryPanel,
    GiveawayInitialModal,
    GiveawayManagePanel,
    GiveawaySetupPanel,
    ParticipantsPaginator,
    RerollPanel,
    accent_for,
    banner_file,
    banner_name,
    build_dm_failed_card,
    build_dm_receipt,
    build_finalists_card,
    build_giveaway_view,
    build_no_winner_card,
    build_split_result_card,
    build_split_steal_dm,
    build_winner_dm,
    build_winners_card,
    card,
    coins,
    display_prize,
    json_dict,
    json_list,
    picture,
    send_result,
    simple_card,
    tree,
    ts,
)
from utils.activity_cache import activity_cache
from utils.command_gate import CommandGate
from utils.config_cache import ConfigCacheManager
from utils.decorators import require_bot_in_guild
from utils.mentions import allowed_mentions_for, can_mention_role
from utils.permissions import check as perm_check, require_perm
from utils.rate_limiter import command_cooldown
from utils.ui import get_random_giveaway_color
from utils.members import person_name, resolve_member

# Re-exported for callers that import them from the cog.
parse_duration = logic.parse_duration
format_duration = logic.format_duration
calculate_win_probability = logic.calculate_win_probability
get_random_giveaway_color = get_random_giveaway_color

logger = logging.getLogger("dexel.giveaway")

MODULE = "giveaways"

# Card edit debounce, modelled on ChannelChatWorker (utils/spam_filter.py).
CARD_IDLE_WINDOW_S = 2.5
CARD_MAX_CEILING_S = 7.5
CARD_MIN_GAP_S = 2.5
CARD_WORKER_IDLE_TIMEOUT_S = 30.0

POINT_DAYS = 30


async def _ack(interaction: discord.Interaction, ephemeral: bool = True, thinking: bool = True) -> None:
    """Answer the button at once. With `thinking`, the member sees "Dexel is thinking..." until the reply lands,
    so a slow step (a DM, the database) never looks like nothing happened. Edits in place pass thinking=False."""
    if not interaction.response.is_done():
        try:
            await interaction.response.defer(ephemeral=ephemeral, thinking=thinking)
        except (discord.InteractionResponded, discord.HTTPException):
            pass


async def _reply(interaction: discord.Interaction, view: discord.ui.LayoutView) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True)
    else:
        await interaction.response.send_message(view=view, ephemeral=True)


class GiveawayCardWorker:
    """
    Coalesces card edits for one giveaway. The first change edits immediately; later changes reset a
    2.5s idle window (hard ceiling 7.5s) and then produce one edit with fresh numbers. Edits are at
    least 2.5s apart, which keeps a busy giveaway well under Discord's message edit rate limit.
    """

    def __init__(self, cog: "Giveaway", gid: int) -> None:
        self.cog, self.gid = cog, gid
        self.event = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        self.last_edit = 0.0

    def poke(self) -> None:
        self.event.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._loop())

    async def _edit(self) -> None:
        gap = self.last_edit + CARD_MIN_GAP_S - time.monotonic()
        if gap > 0:
            await asyncio.sleep(gap)
        self.last_edit = time.monotonic()
        await self.cog.render_card(self.gid)

    async def _loop(self) -> None:
        try:
            while True:
                try:
                    await asyncio.wait_for(self.event.wait(), timeout=CARD_WORKER_IDLE_TIMEOUT_S)
                except asyncio.TimeoutError:
                    break
                self.event.clear()
                await self._edit()
                start = time.monotonic()
                idle_end, ceiling = start + CARD_IDLE_WINDOW_S, start + CARD_MAX_CEILING_S
                dirty = False
                while True:
                    remaining = min(idle_end, ceiling) - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(self.event.wait(), timeout=remaining)
                        self.event.clear()
                        dirty = True
                        idle_end = time.monotonic() + CARD_IDLE_WINDOW_S
                    except asyncio.TimeoutError:
                        break
                if dirty:
                    await self._edit()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"Card worker for giveaway {self.gid} stopped: {e}")
        finally:
            if self.cog.card_workers.get(self.gid) is self:
                self.cog.card_workers.pop(self.gid, None)


@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
class Giveaway(commands.GroupCog, name="giveaway", description="Run giveaways in your server"):
    """Giveaways with requirements, bonus entries and Split or Steal."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.card_workers: Dict[int, GiveawayCardWorker] = {}
        self._banners: Dict[int, str] = {}      # giveaway -> picture file name on its card (see _card_parts)
        self._swept = False
        self.giveaway_check_loop.start()

    @property
    def db(self) -> Any:
        return getattr(self.bot, "db_manager", None)

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(*PERSISTENT_ITEMS)
        if self.bot.is_ready():
            await self._startup_sweep()

    async def cog_unload(self) -> None:
        self.giveaway_check_loop.cancel()
        self.bot.remove_dynamic_items(*PERSISTENT_ITEMS)
        for w in self.card_workers.values():
            if w.task and not w.task.done():
                w.task.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self._startup_sweep()

    async def _startup_sweep(self) -> None:
        if self._swept or not self.db:
            return
        self._swept = True
        try:
            n = await self.db.reset_stale_concluding_giveaways()
            if n:
                logger.warning(f"Reset {n} giveaway(s) stuck mid-draw from a previous run.")
        except Exception as e:
            logger.error(f"Giveaway startup sweep failed: {e}")

    # =========================================================================
    # Card rendering
    # =========================================================================

    def poke_card(self, gid: int) -> None:
        worker = self.card_workers.get(gid)
        if worker is None:
            worker = self.card_workers[gid] = GiveawayCardWorker(self, gid)
        worker.poke()

    @staticmethod
    def _dashboard_changed(guild_id: Optional[int]) -> None:
        """Every giveaway state change goes through render_card or launch, so the dashboard's cached copy is
        dropped here once, whichever path (slash command, button, API, AI) made the change."""
        if guild_id:
            ConfigCacheManager.clear_api_cache(int(guild_id))

    def _can_attach(self, channel: Any) -> bool:
        guild = getattr(channel, "guild", None)
        try:
            return bool(channel.permissions_for(guild.me).attach_files) if guild is not None else True
        except Exception:
            return True

    async def _card_parts(self, gaw: Dict[str, Any], channel: Any = None) -> Tuple[discord.ui.LayoutView, Optional[discord.File]]:
        """The card view, plus its picture when the picture changed since the last post or edit (status or prize).
        Pictures re-upload only then; counts and times are text."""
        gid = int(gaw["giveaway_id"])
        count = await self.db.get_giveaway_entry_count(gid)
        last_in = None
        if gaw.get("status") == "active" and count and hasattr(self.db, "get_latest_giveaway_entrant"):
            try:
                last_in = await self.db.get_latest_giveaway_entrant(gid)
            except Exception:
                last_in = None
        name = banner_name(gaw)
        file = None
        if self._banners.get(gid) != name and (channel is None or self._can_attach(channel)):
            file = await banner_file(gaw)
        has_picture = file is not None or self._banners.get(gid) == name
        return build_giveaway_view(gaw, count, banner=name if has_picture else None, last_in=last_in), file

    async def render_card(self, gid: int, gaw: Optional[Dict[str, Any]] = None) -> bool:
        """Edits the giveaway's channel message to match the database right now."""
        if gaw is None:
            row = await self.db.get_giveaway(gid)
            if not row:
                return False
            gaw = dict(row)
        self._dashboard_changed(gaw.get("guild_id"))
        if not gaw.get("message_id"):
            return False
        channel = self.bot.get_channel(gaw["channel_id"])
        if channel is None:
            return False
        view, file = await self._card_parts(gaw, channel)
        try:
            kwargs: Dict[str, Any] = {"view": view, "allowed_mentions": discord.AllowedMentions.none()}
            if file is not None:
                kwargs["attachments"] = [file]
            await channel.get_partial_message(gaw["message_id"]).edit(**kwargs)
            if file is not None:
                self._banners[gid] = file.filename
            return True
        except discord.NotFound:
            logger.info(f"Giveaway {gid} message is gone (deleted by someone).")
        except discord.HTTPException as e:
            logger.warning(f"Could not update giveaway {gid} card: {e}")
        return False

    async def _channel_send(self, gaw: Dict[str, Any], **kwargs: Any) -> Optional[discord.Message]:
        channel = self.bot.get_channel(gaw["channel_id"])
        if channel is None:
            logger.warning(f"Giveaway {gaw['giveaway_id']}: channel {gaw['channel_id']} not found for announcement.")
            return None
        try:
            return await channel.send(**kwargs)
        except discord.HTTPException as e:
            logger.error(f"Giveaway {gaw['giveaway_id']}: announcement failed: {e}")
            return None

    async def _dm(self, user_id: int, view: discord.ui.LayoutView, file: Optional[discord.File] = None) -> str:
        """'ok', 'closed' (DMs off) or 'failed' (anything else, e.g. rate limits)."""
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(view=view, **({"file": file} if file else {}))
            return "ok"
        except discord.Forbidden:
            return "closed"
        except discord.HTTPException as e:
            if getattr(e, "code", None) == 50007:
                return "closed"
            logger.warning(f"Giveaway DM to {user_id} failed: {e}")
            return "failed"
        except Exception as e:
            logger.warning(f"Giveaway DM to {user_id} failed: {e}")
            return "failed"

    def _guild_name(self, gaw: Dict[str, Any]) -> str:
        guild = self.bot.get_guild(gaw["guild_id"])
        return guild.name if guild else "the server"

    # =========================================================================
    # Gates for buttons
    # =========================================================================

    async def _component_gate(self, interaction: discord.Interaction, key: str) -> bool:
        """DynamicItems skip the view gate, so run commandGate, configGate and permissions here."""
        from utils.command_gate import blacklist_reason

        blocked = blacklist_reason(interaction)
        if blocked:
            await send_result(interaction, blocked, ok=False)
            return False
        if interaction.guild_id is None:
            return True
        allowed, reason = await CommandGate.check_component(self.bot, interaction, MODULE)
        if allowed and getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(interaction.guild_id, MODULE):
                allowed, reason = False, "Giveaways are turned off in this server."
        if allowed:
            allowed, reason = perm_check(interaction.user, MODULE, "components", key)
        if not allowed:
            await send_result(interaction, reason or "Giveaways are turned off here.", ok=False)
        return allowed

    def _can_manage(self, member: Any, gaw: Dict[str, Any], key: str = "giveaway edit") -> Tuple[bool, str]:
        return perm_check(member, MODULE, "commands", key, record_owner_id=gaw.get("host_id"))

    # =========================================================================
    # Entrant actions
    # =========================================================================

    async def _member(self, guild: discord.Guild, user: Any) -> Optional[discord.Member]:
        if isinstance(user, discord.Member):
            return user
        return await resolve_member(guild, user.id)

    def _ticket_text(self, member: discord.Member, gaw: Dict[str, Any]) -> Tuple[int, str]:
        mults = logic.parse_multipliers(gaw.get("ticket_multipliers"))
        tickets, role_id = logic.compute_tickets([r.id for r in member.roles], mults)
        bonus = ""
        if role_id:
            role = member.guild.get_role(int(role_id))
            bonus = f"{tickets}x from {role.name if role else 'a bonus role'}"
        return tickets, bonus

    async def handle_enter(self, interaction: discord.Interaction, gid: int) -> None:
        await _ack(interaction)
        if not await self._component_gate(interaction, "enter"):
            return
        row = await self.db.get_giveaway(gid)
        if not row:
            return await _reply(interaction, simple_card("Not found", "This giveaway no longer exists."))
        gaw = dict(row)
        if gaw["status"] == "paused":
            return await _reply(interaction, simple_card("Paused", "The host paused this giveaway. Try again later.", gaw))
        if gaw["status"] != "active" or ts(gaw["ends_at"]) <= int(time.time()):
            return await _reply(interaction, simple_card("Closed", "This giveaway isn't taking entries anymore.", gaw))

        guild = interaction.guild
        member = await self._member(guild, interaction.user) if guild else None
        if member is None:
            return await send_result(interaction, "Dexel couldn't find you in this server.", ok=False)

        existing = await self.db.get_user_giveaway_entry(gid, member.id)
        if existing:
            return await self._show_panel(interaction, gaw, member, entered=True, title="You're already in")

        points = activity_cache.get_user_total_points(guild.id, member.id, days=POINT_DAYS) if gaw.get("min_points") else 0.0
        fails = logic.check_eligibility(gaw, [r.id for r in member.roles], member.created_at, member.joined_at, points)
        if fails:
            return await _reply(interaction, simple_card("You can't enter yet", tree(fails), gaw))

        tickets, bonus = self._ticket_text(member, gaw)
        result = await self.db.try_add_giveaway_entry(gid, member.id, tickets)
        if result == "exists":
            return await self._show_panel(interaction, gaw, member, entered=True, title="You're already in")
        if result == "full":
            return await _reply(interaction, simple_card("Full", "This giveaway has reached its member limit.", gaw))
        if result != "ok":
            return await _reply(interaction, simple_card("Closed", "This giveaway isn't taking entries anymore.", gaw))

        count, total = await self.db.get_giveaway_pool_stats(gid)
        pct, ratio = logic.calculate_win_probability(tickets, total, gaw["winner_count"])
        dm = await self._dm(member.id, build_dm_receipt(gaw, member.id, guild.name, tickets, bonus, pct, ratio))
        if dm == "closed":
            # Winners are told by DM, so an entrant must be reachable.
            await self.db.remove_giveaway_entry(gid, member.id)
            return await _reply(interaction, simple_card(
                "Turn on DMs to enter",
                "Dexel tells winners by DM, and yours are closed.\n"
                + tree(["Open this server's menu and choose **Privacy Settings**.",
                        "Turn on **Direct Messages**, then press **Enter** again."]),
                gaw,
            ))

        self.poke_card(gid)
        note = "Dexel sent a receipt to your DMs." if dm == "ok" else "Dexel couldn't send your DM receipt right now, but you're in."
        body = tree([
            f"Your entries: {coins(tickets)}" + (f" ({bonus})" if bonus else ""),
            f"Your odds right now: about {pct}%" + (f" (1 in {ratio})" if ratio else ""),
            f"Everyone: {logic.entries_word(total)} from {logic.members_word(count)}",
        ]) + f"\n-# {note}"
        await interaction.followup.send(view=EntryPanel(gid, member.id, accent_for(gaw), "You're in", body, entered=True), ephemeral=True)

        cap = gaw.get("max_participants")
        if cap and count >= cap:
            asyncio.create_task(self.conclude_giveaway(gid))

    async def _show_panel(self, interaction: discord.Interaction, gaw: Dict[str, Any], member: discord.Member, *, entered: bool, title: str) -> None:
        gid = int(gaw["giveaway_id"])
        count, total = await self.db.get_giveaway_pool_stats(gid)
        if entered:
            entry = await self.db.get_user_giveaway_entry(gid, member.id)
            tickets = entry["ticket_count"] if entry else 1
            pct, ratio = logic.calculate_win_probability(tickets, total, gaw["winner_count"])
            body = tree([
                f"Your entries: {coins(tickets)}",
                f"Your odds right now: about {pct}%" + (f" (1 in {ratio})" if ratio else ""),
                f"Everyone: {logic.entries_word(total)} from {logic.members_word(count)}",
            ]) + "\n-# Got a new bonus role? Press **Refresh my entries**."
        else:
            points = activity_cache.get_user_total_points(member.guild.id, member.id, days=POINT_DAYS) if gaw.get("min_points") else 0.0
            fails = logic.check_eligibility(gaw, [r.id for r in member.roles], member.created_at, member.joined_at, points)
            tickets, bonus = self._ticket_text(member, gaw)
            pct, ratio = logic.calculate_win_probability(tickets, total + tickets, gaw["winner_count"])
            lines = [f"If you enter: {coins(tickets)} about {pct}% to win"]
            lines += fails or ["You meet every requirement."]
            body = tree(lines)
        can_enter = gaw["status"] == "active"
        await interaction.followup.send(
            view=EntryPanel(gid, member.id, accent_for(gaw), title, body, entered=entered, can_enter=can_enter),
            ephemeral=True,
        )

    async def handle_odds(self, interaction: discord.Interaction, gid: int) -> None:
        await _ack(interaction)
        if not await self._component_gate(interaction, "odds"):
            return
        row = await self.db.get_giveaway(gid)
        if not row or not interaction.guild:
            return await _reply(interaction, simple_card("Not found", "This giveaway no longer exists."))
        gaw = dict(row)
        member = await self._member(interaction.guild, interaction.user)
        if member is None:
            return
        entered = bool(await self.db.get_user_giveaway_entry(gid, member.id))
        await self._show_panel(interaction, gaw, member, entered=entered, title="Your odds" if entered else "Can you enter?")

    async def handle_reenter(self, interaction: discord.Interaction, gid: int) -> None:
        """Recalculate bonus entries from current roles. Requirements were settled at entry time."""
        await _ack(interaction)
        if not await self._component_gate(interaction, "enter"):
            return
        row = await self.db.get_giveaway(gid)
        if not row or not interaction.guild:
            return await _reply(interaction, simple_card("Not found", "This giveaway no longer exists."))
        gaw = dict(row)
        member = await self._member(interaction.guild, interaction.user)
        if member is None:
            return
        tickets, _ = self._ticket_text(member, gaw)
        if not await self.db.update_giveaway_entry_tickets(gid, member.id, tickets):
            return await _reply(interaction, simple_card("Closed", "This giveaway isn't open, or you're not in it.", gaw))
        self.poke_card(gid)
        await self._show_panel(interaction, gaw, member, entered=True, title="Entries refreshed")

    async def handle_leave(self, interaction: discord.Interaction, gid: int, *, from_dm: bool) -> None:
        await _ack(interaction, thinking=False)
        if not from_dm and not await self._component_gate(interaction, "leave"):
            return
        removed = await self.db.remove_giveaway_entry(gid, interaction.user.id)
        if removed:
            self.poke_card(gid)
            view = card("You left the giveaway", "Your entries were removed.", emoji="door")
        else:
            view = card("Nothing to leave", "You're not in this giveaway, or it has already ended.", emoji="alert")
        if from_dm:
            try:
                await interaction.edit_original_response(view=view)
            except discord.HTTPException:
                await interaction.followup.send(view=view)
        else:
            await interaction.edit_original_response(view=view)

    async def handle_participants(self, interaction: discord.Interaction, gid: int) -> None:
        await _ack(interaction)
        if not await self._component_gate(interaction, "participants"):
            return
        row = await self.db.get_giveaway(gid)
        if not row:
            return await _reply(interaction, simple_card("Not found", "This giveaway no longer exists."))
        total = await self.db.get_giveaway_entry_count(gid)
        pager = ParticipantsPaginator(self, gid, interaction.user.id, total, accent_for(dict(row)))
        await pager.render()
        await interaction.followup.send(view=pager, ephemeral=True)

    # =========================================================================
    # Launch (wizard and API)
    # =========================================================================

    async def launch_giveaway(
        self,
        *,
        guild: discord.Guild,
        channel: Any,
        host: Any,
        params: logic.GiveawayParams,
        required_role_id: Optional[int] = None,
        blocked_role_id: Optional[int] = None,
        ping_role: Optional[discord.Role] = None,
        color: Optional[int] = None,
        starts_at: Optional[datetime] = None,
    ) -> Tuple[bool, str, Optional[int], Optional[str]]:
        """Validates, then posts the card (with the ping inside it), or stores it as scheduled when `starts_at` is
        in the future: nothing is posted until then. Returns (ok, message, giveaway_id, jump_url)."""
        errors = logic.validate_params(params)
        problem = logic.start_problem(starts_at)
        if problem:
            errors.append(problem)
        if errors:
            return False, tree(errors), None, None
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
            return False, "Pick a text channel in this server.", None, None
        member = await self._member(guild, host)
        if member is None:
            return False, "Dexel couldn't find you in this server.", None, None
        allowed, reason = perm_check(member, MODULE, "commands", "giveaway create")
        if not allowed:
            return False, reason, None, None
        mine = channel.permissions_for(member)
        if not (mine.view_channel and mine.send_messages):
            return False, f"You can't post in {channel.mention}, so you can't start a giveaway there.", None, None
        me = channel.permissions_for(guild.me)
        if not (me.view_channel and me.send_messages):
            return False, f"Dexel needs View Channel and Send Messages in {channel.mention}.", None, None
        if ping_role is not None and not can_mention_role(member, ping_role, channel):
            return False, f"You can't ping {ping_role.mention} yourself, so Dexel won't ping it for you.", None, None
        for rid in (required_role_id, blocked_role_id):
            role = guild.get_role(rid) if rid else None
            if rid and (role is None or role.is_default() or role.managed):
                return False, "Pick normal roles for requirements, not @everyone or bot roles.", None, None

        start = starts_at or datetime.now(timezone.utc)
        gid = await self.db.create_giveaway(
            guild_id=guild.id,
            channel_id=channel.id,
            host_id=member.id,
            prize=params.prize,
            winner_count=params.winner_count,
            ends_at=start + timedelta(seconds=params.duration_s),
            max_participants=params.max_participants,
            min_points=params.min_points,
            required_role_id=required_role_id,
            blocked_role_id=blocked_role_id,
            min_account_age=params.min_account_age,
            min_server_age=params.min_server_age,
            ticket_multipliers=params.ticket_multipliers,
            custom_rules=params.custom_rules,
            claim_info=params.claim_info or None,
            giveaway_type=params.giveaway_type,
            decision_duration_seconds=params.decision_s,
            color=color if color is not None else get_random_giveaway_color().value,
            starts_at=starts_at,
            ping_role_id=ping_role.id if ping_role is not None else None,
        )
        self._dashboard_changed(guild.id)
        if starts_at is not None:
            return True, f"Scheduled. It starts <t:{ts(starts_at)}:R>.", gid, None

        gaw = dict(await self.db.get_giveaway(gid))
        msg, error = await self._post_card(gaw, channel, member)
        if msg is None:
            await self.db.delete_giveaway(gid)
            return False, error, None, None
        return True, "Giveaway launched.", gid, msg.jump_url

    async def _post_card(self, gaw: Dict[str, Any], channel: discord.TextChannel,
                         host: Optional[discord.Member]) -> Tuple[Optional[discord.Message], str]:
        """Posts the giveaway card and saves its message ID. The ping role (if any) is mentioned inside the card,
        and only pinged when the host could ping it themselves."""
        gid = int(gaw["giveaway_id"])
        self._banners.pop(gid, None)
        view, file = await self._card_parts(gaw, channel)
        role = channel.guild.get_role(int(gaw["ping_role_id"])) if gaw.get("ping_role_id") else None
        mentions = discord.AllowedMentions.none()
        if role is not None and host is not None:
            mentions = allowed_mentions_for(host, channel, roles=[role], users=False)
        msg = None
        try:
            msg = await channel.send(view=view, allowed_mentions=mentions, **({"file": file} if file else {}))
            await self.db.update_giveaway_message_id(gid, msg.id)
            if file is not None:
                self._banners[gid] = file.filename
            return msg, ""
        except Exception as e:
            logger.error(f"Posting giveaway {gid} failed: {e}")
            if msg is not None:
                try:
                    await msg.delete()
                except discord.HTTPException:
                    pass
            if isinstance(e, discord.Forbidden):
                return None, f"Dexel can't post in {channel.mention}. Check its channel permissions."
            return None, "Something went wrong while posting the giveaway. Try again."

    async def start_scheduled_giveaway(self, gid: int) -> bool:
        """Start time reached: claim it (one caller wins), shift the end by any lateness, post the card.
        If it can't be posted the giveaway is cancelled and the host is told by DM."""
        row = await self.db.activate_scheduled_giveaway(gid)
        if not row:
            return False
        gaw = dict(row)
        guild = self.bot.get_guild(gaw["guild_id"])
        channel = self.bot.get_channel(gaw["channel_id"])
        host = await self._member(guild, discord.Object(gaw["host_id"])) if guild and gaw.get("host_id") else None
        error = "Dexel can't find its channel any more."
        msg = None
        if guild is not None and isinstance(channel, discord.TextChannel):
            msg, error = await self._post_card(gaw, channel, host)
        if msg is None:
            await self.db.cancel_giveaway(gid)
            self._dashboard_changed(gaw.get("guild_id"))
            if gaw.get("host_id"):
                await self._dm(int(gaw["host_id"]), card(
                "Your giveaway couldn't start",
                f"The giveaway for **{display_prize(gaw)}** was cancelled because it couldn't be posted. {error}",
                gaw, emoji="alert", footer=f"Giveaway ID: {gid}"))
            return False
        self._dashboard_changed(gaw.get("guild_id"))
        return True

    # =========================================================================
    # Draws
    # =========================================================================

    async def _pick_members(self, guild: Optional[discord.Guild], entries: List[Any], n: int, exclude: List[int] = ()) -> List[int]:
        """Weighted random order, skipping anyone who has left the server."""
        order = logic.weighted_order([(e["user_id"], e["ticket_count"]) for e in entries], exclude)
        picked: List[int] = []
        for uid in order:
            if len(picked) >= n:
                break
            if guild is not None:
                member = await resolve_member(guild, uid)
                if member is None:
                    continue
            picked.append(uid)
        return picked

    async def conclude_giveaway(self, giveaway_id: int, triggered_by: Optional[int] = None) -> Tuple[bool, List[int]]:
        """Draws winners (or Split or Steal finalists). Safe to call from several places at once."""
        if not self.db:
            return False, []
        row = await self.db.mark_giveaway_concluding(giveaway_id)
        if not row:
            return False, []
        gaw = dict(row)
        try:
            entries = await self.db.get_giveaway_entries(giveaway_id)
            guild = self.bot.get_guild(gaw["guild_id"])
            tickets = sum(e["ticket_count"] for e in entries)
            if gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL:
                finalists = await self._pick_members(guild, entries, 2)
                if len(finalists) == 2:
                    await self._start_split_steal(gaw, finalists, len(entries), tickets, triggered_by)
                    return True, finalists
                winners = finalists  # 0 or 1 eligible member: plain ending
            else:
                winners = await self._pick_members(guild, entries, int(gaw["winner_count"]))

            ended = await self.db.end_giveaway(giveaway_id, winners, expected=("concluding",))
            if not ended:
                return False, []
            gaw = dict(ended)
            await self.db.record_giveaway_draw(giveaway_id, "draw", triggered_by, len(entries), tickets, winners)
            await self.render_card(giveaway_id, gaw)
            await self._announce_winners(gaw, winners, note=(
                "There weren't enough entrants for Split or Steal, so it's all yours."
                if winners and gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL else ""))
            await self._dm_winners(gaw, winners)
            return True, winners
        except Exception as e:
            logger.error(f"Drawing giveaway {giveaway_id} failed; putting it back to active: {e}", exc_info=True)
            await self.db.revert_giveaway_concluding(giveaway_id)
            return False, []

    def _names(self, gaw: Dict[str, Any], users: List[int]) -> List[str]:
        guild = self.bot.get_guild(gaw["guild_id"])
        out = []
        for u in users:
            out.append(person_name(self.bot, guild if hasattr(guild, "get_member") else None, u, "a winner"))
        return out

    async def _announce_winners(self, gaw: Dict[str, Any], winners: List[int], *, reroll: bool = False,
                                kept: List[int] = (), note: str = "") -> None:
        """The winners card (or 'no winner') with its picture; winners are pinged inside the card."""
        gid = int(gaw["giveaway_id"])
        if winners:
            file = await picture("winner", display_prize(gaw), self._names(gaw, winners), gid, reroll=reroll,
                                 filename=f"giveaway_{gid}_winner.png")
            view = build_winners_card(gaw, winners, image=file.filename if file else None, reroll=reroll, kept=kept, note=note)
            mentions = discord.AllowedMentions(users=[discord.Object(int(w)) for w in winners], roles=False, everyone=False)
        else:
            file = await picture("no_winner", display_prize(gaw), gid, filename=f"giveaway_{gid}_none.png")
            view = build_no_winner_card(gaw, image=file.filename if file else None)
            mentions = discord.AllowedMentions.none()
        await self._channel_send(gaw, view=view, allowed_mentions=mentions, **({"file": file} if file else {}))

    async def _dm_winners(self, gaw: Dict[str, Any], winners: List[int], *, reroll: bool = False) -> None:
        name = self._guild_name(gaw)
        gid = int(gaw["giveaway_id"])

        async def one(w: int) -> bool:
            file = await picture("winner", display_prize(gaw), self._names(gaw, [w]), gid, reroll=reroll,
                                 filename=f"giveaway_{gid}_you_won.png")
            view = build_winner_dm(gaw, name, reroll=reroll, image=file.filename if file else None)
            return await self._dm(w, view, file) == "ok"

        # All winners at once, so "End now" and the channel post don't wait on DMs one by one.
        results = await asyncio.gather(*(one(w) for w in winners))
        failed = [w for w, sent in zip(winners, results) if not sent]
        if failed:
            await self._channel_send(
                gaw,
                view=build_dm_failed_card(gaw, failed, "their claim instructions"),
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(gaw["host_id"])] if gaw.get("host_id") else [], roles=False, everyone=False),
            )

    async def _start_split_steal(self, gaw: Dict[str, Any], finalists: List[int], entrants: int, tickets: int, triggered_by: Optional[int]) -> None:
        gid = int(gaw["giveaway_id"])
        deadline = datetime.now(timezone.utc) + timedelta(seconds=int(gaw.get("decision_duration_seconds") or 86400))
        row = await self.db.set_giveaway_decision_pending(gid, finalists, deadline)
        if not row:
            raise RuntimeError("giveaway left 'concluding' during the finalist draw")
        gaw = dict(row)
        await self.db.record_giveaway_draw(gid, "finalists", triggered_by, entrants, tickets, finalists)
        await self.render_card(gid, gaw)
        file = await picture("versus", *self._names(gaw, finalists), display_prize(gaw), gid,
                             filename=f"giveaway_{gid}_finalists.png")
        await self._channel_send(
            gaw,
            view=build_finalists_card(gaw, finalists, deadline, image=file.filename if file else None),
            allowed_mentions=discord.AllowedMentions(users=[discord.Object(f) for f in finalists], roles=False, everyone=False),
            **({"file": file} if file else {}),
        )
        name = self._guild_name(gaw)
        sent = await asyncio.gather(*(self._dm(f, build_split_steal_dm(gaw, f, name)) for f in finalists))
        failed = [f for f, r in zip(finalists, sent) if r != "ok"]
        if failed:
            await self._channel_send(
                gaw,
                view=card("Turn on your DMs",
                          f"{', '.join(f'<@{f}>' for f in failed)} Dexel couldn't DM you your Split or Steal choice. "
                          "Turn on DMs from this server, then ask the host to end the round.",
                          gaw, emoji="alert", footer=f"Giveaway ID: {gid}"),
                allowed_mentions=discord.AllowedMentions(users=[discord.Object(f) for f in failed], roles=False, everyone=False),
            )

    async def handle_split_steal_choice(self, interaction: discord.Interaction, gid: int, choice: str) -> None:
        await _ack(interaction, ephemeral=False, thinking=False)
        res = await self.db.record_split_steal_decision(gid, interaction.user.id, choice)
        if res is None:
            return await send_result(interaction, "Choice not recorded. This round is closed, or you already chose.", ok=False)
        decisions, finalists = res
        locked = card(
            f"You chose {choice}",
            "Your choice is locked in and secret. You get the result here and in the server once both finalists choose.",
            emoji=choice,
        )
        try:
            await interaction.edit_original_response(view=locked)
        except discord.HTTPException:
            await interaction.followup.send(view=locked)
        if len(finalists) == 2 and all(str(f) in decisions for f in finalists):
            await self.resolve_split_steal(gid)

    async def resolve_split_steal(self, gid: int, triggered_by: Optional[int] = None) -> Tuple[bool, List[int]]:
        """Reveal. Runs when both chose, when the deadline passes, or when the host ends it early."""
        row = await self.db.mark_giveaway_resolving(gid)
        if not row:
            return False, []
        gaw = dict(row)
        try:
            finalists = [int(f) for f in json_list(gaw.get("winners"))]
            decisions = json_dict(gaw.get("split_steal_data"))
            p1, p2 = (finalists + [0, 0])[:2]
            c1, c2 = decisions.get(str(p1)), decisions.get(str(p2))
            outcome = logic.split_steal_outcome(c1, c2)
            winners = {"both_split": [p1, p2], "p1_steals": [p1], "p2_steals": [p2]}.get(outcome, [])
            ended = await self.db.end_giveaway(gid, winners, expected=("resolving",))
            if not ended:
                return False, []
            gaw = dict(ended)
            await self.db.record_giveaway_draw(gid, "split_steal", triggered_by, 2, 2, winners)
            await self.render_card(gid, gaw)

            names = self._names(gaw, [p1, p2])
            thief = 1 if outcome == "p2_steals" else 0
            file = await picture("split_result", SPLIT_ART_KIND[outcome], names[0], names[1], display_prize(gaw), thief, gid,
                                 filename=f"giveaway_{gid}_result.png")
            result = build_split_result_card(gaw, outcome, p1, p2, c1, c2, image=file.filename if file else None)
            await self._channel_send(gaw, view=result,
                                     allowed_mentions=discord.AllowedMentions(users=[discord.Object(p) for p in (p1, p2) if p],
                                                                              roles=False, everyone=False),
                                     **({"file": file} if file else {}))
            for p in (p1, p2):
                if p:
                    await self._dm(p, build_split_result_card(gaw, outcome, p1, p2, c1, c2))
            await self._dm_winners(gaw, winners)
            return True, winners
        except Exception as e:
            logger.error(f"Resolving Split or Steal {gid} failed; reopening the round: {e}", exc_info=True)
            await self.db.pool.execute("UPDATE giveaways SET status = 'decision_pending' WHERE giveaway_id = $1 AND status = 'resolving'", gid)
            return False, []

    async def reroll_winners(
        self, gid: int, guild_id: int, keep_ids: List[int], triggered_by: Optional[int] = None
    ) -> Tuple[bool, str, List[int], List[int]]:
        """Replace every winner not in keep_ids with a new one. Returns (ok, message, new, all)."""
        row = await self.db.get_giveaway(gid)
        if not row or row["guild_id"] != guild_id:
            return False, "Giveaway not found.", [], []
        gaw = dict(row)
        if gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL:
            return False, "Split or Steal giveaways can't be rerolled.", [], []
        if gaw["status"] != "ended":
            return False, "You can only reroll a giveaway that has ended.", [], []
        current = [int(w) for w in json_list(gaw.get("winners"))]
        keep, slots = logic.reroll_plan(current, keep_ids, int(gaw["winner_count"]))
        if slots <= 0:
            return False, "Everyone already has a prize. Nothing to reroll.", [], current
        past = await self.db.pool.fetch("SELECT winners FROM giveaway_draws WHERE giveaway_id = $1", gid)
        exclude = set(current)
        for r in past:
            exclude.update(int(w) for w in json_list(r["winners"]))
        entries = await self.db.get_giveaway_entries(gid)
        new = await self._pick_members(self.bot.get_guild(guild_id), entries, slots, list(exclude))
        if not new:
            return False, "There's no one left who can win.", [], current
        final = keep + new
        updated = await self.db.replace_giveaway_winners(gid, current, final)
        if not updated:
            return False, "Someone else changed the winners just now. Try again.", [], current
        gaw = dict(updated)
        await self.db.record_giveaway_draw(gid, "reroll", triggered_by, len(entries), sum(e["ticket_count"] for e in entries), new, keep)
        await self.render_card(gid, gaw)
        await self._announce_winners(gaw, new, reroll=True, kept=keep)
        await self._dm_winners(gaw, new, reroll=True)
        kept = f" Kept: {', '.join(f'<@{k}>' for k in keep)}." if keep else ""
        return True, f"New winner(s): {', '.join(f'<@{w}>' for w in new)}.{kept}", new, final

    # =========================================================================
    # Host actions (shared by slash commands, /giveaway info and the API)
    # =========================================================================

    async def pause_giveaway(self, gid: int, guild_id: int) -> Tuple[bool, str]:
        row = await self.db.get_giveaway(gid)
        if not row or row["guild_id"] != guild_id:
            return False, "Giveaway not found."
        updated = await self.db.pause_giveaway(gid)
        if not updated:
            return False, "Only a running giveaway can be paused."
        await self.render_card(gid, dict(updated))
        return True, "Paused. The timer is frozen until you resume."

    async def resume_giveaway(self, gid: int, guild_id: int) -> Tuple[bool, str]:
        row = await self.db.get_giveaway(gid)
        if not row or row["guild_id"] != guild_id:
            return False, "Giveaway not found."
        updated = await self.db.resume_giveaway(gid)
        if not updated:
            return False, "Only a paused giveaway can be resumed."
        await self.render_card(gid, dict(updated))
        return True, f"Resumed. It now ends <t:{ts(updated['ends_at'])}:R>."

    async def end_giveaway_now(self, gid: int, guild_id: int, triggered_by: Optional[int] = None) -> Tuple[bool, str, List[int]]:
        row = await self.db.get_giveaway(gid)
        if not row or row["guild_id"] != guild_id:
            return False, "Giveaway not found.", []
        if row["status"] == "decision_pending":
            ok, winners = await self.resolve_split_steal(gid, triggered_by)
        elif row["status"] in logic.OPEN:
            ok, winners = await self.conclude_giveaway(gid, triggered_by)
        else:
            return False, "This giveaway has already ended.", []
        if not ok:
            return False, "It's already being drawn. Give it a moment.", []
        w = ", ".join(f"<@{x}>" for x in winners) or "nobody"
        return True, f"Ended. Winner(s): {w}.", winners

    async def cancel_giveaway(self, gid: int, guild_id: int) -> Tuple[bool, str]:
        row = await self.db.get_giveaway(gid)
        if not row or row["guild_id"] != guild_id:
            return False, "Giveaway not found."
        updated = await self.db.cancel_giveaway(gid)
        if not updated:
            return False, "This giveaway has already finished."
        await self.render_card(gid, dict(updated))
        return True, "Cancelled. No winners were drawn."

    async def edit_giveaway_fields(
        self,
        gaw: Dict[str, Any],
        *,
        editor: Any = None,
        prize: Optional[str] = None,
        winners: Optional[int] = None,
        add_duration: Optional[str] = None,
        max_participants: Optional[int] = None,
        claim_info: Optional[str] = None,
        starts: Optional[str] = None,
        starts_at: Optional[datetime] = None,
        roles: Optional[Dict[str, Optional[int]]] = None,
        min_points: Optional[int] = None,
        min_account_age: Optional[int] = None,
        min_server_age: Optional[int] = None,
        ticket_multipliers: Optional[Dict[str, int]] = None,
        custom_rules: Optional[List[str]] = None,
    ) -> Tuple[bool, str]:
        """Shared by /giveaway edit and the Manage panel.

        Works on scheduled, live and paused giveaways. max_participants=0 removes the limit. `roles` maps
        required_role_id / blocked_role_id / ping_role_id to a role ID, or None to clear it. `starts` is member text
        ('in 2h', 'sat 20:00', 'now') and `starts_at` a time; both only apply to scheduled giveaways and keep the
        running time the same."""
        gid = int(gaw["giveaway_id"])
        status = gaw["status"]
        if status not in logic.EDITABLE:
            return False, "Only scheduled, running or paused giveaways can be edited."
        is_ss = gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL
        if winners is not None and is_ss:
            return False, "Split or Steal always has 2 finalists."
        if winners is not None and not (logic.WINNERS_MIN <= winners <= logic.WINNERS_MAX):
            return False, f"Pick between {logic.WINNERS_MIN} and {logic.WINNERS_MAX} winners."
        if max_participants is not None and not (0 <= max_participants <= logic.PARTICIPANTS_MAX):
            return False, f"The member limit must be between 0 and {logic.PARTICIPANTS_MAX:,}."
        prize = prize.strip() if prize is not None else None
        if prize is not None and not prize:
            return False, "Add a prize."
        claim_info = claim_info.strip() if claim_info is not None else None
        if claim_info is not None and len(claim_info) > logic.CLAIM_INFO_MAX:
            return False, f"Keep the claim instructions under {logic.CLAIM_INFO_MAX} characters."

        # Everything the setup wizard checks, on the giveaway as it would be after this edit.
        cap_after = gaw.get("max_participants") if max_participants is None else (max_participants or None)
        check = logic.GiveawayParams(
            prize=prize if prize is not None else str(gaw.get("prize") or ""),
            duration_s=logic.DURATION_MIN_S,
            winner_count=winners or int(gaw.get("winner_count") or 1),
            giveaway_type=gaw.get("giveaway_type") or logic.STANDARD,
            decision_s=int(gaw.get("decision_duration_seconds") or 86400),
            max_participants=cap_after,
            min_points=gaw.get("min_points") or 0 if min_points is None else min_points,
            min_account_age=gaw.get("min_account_age") or 0 if min_account_age is None else min_account_age,
            min_server_age=gaw.get("min_server_age") or 0 if min_server_age is None else min_server_age,
            ticket_multipliers=logic.parse_multipliers(gaw.get("ticket_multipliers")) if ticket_multipliers is None else dict(ticket_multipliers),
            custom_rules=[str(r) for r in json_list(gaw.get("custom_rules"))] if custom_rules is None else list(custom_rules),
        )
        errors = logic.validate_params(check)
        if errors:
            return False, " ".join(errors)

        guild = self.bot.get_guild(gaw["guild_id"])
        role_changes: Dict[str, Optional[int]] = {}
        for col, rid in (roles or {}).items():
            if col not in ("required_role_id", "blocked_role_id", "ping_role_id"):
                continue
            if rid is None:
                role_changes[col] = None
                continue
            role = guild.get_role(int(rid)) if guild else None
            if role is None:
                return False, "That role isn't in this server."
            if col == "ping_role_id":
                if status != logic.SCHEDULED:
                    return False, "The ping role can only change before the giveaway starts."
                channel = guild.get_channel(gaw["channel_id"]) if guild else None
                if editor is not None and channel is not None and not can_mention_role(editor, role, channel):
                    return False, f"You can't ping {role.mention} yourself, so Dexel won't ping it for you."
            elif role.is_default() or role.managed:
                return False, "Pick normal roles for requirements, not @everyone or bot roles."
            role_changes[col] = role.id

        now = datetime.now(timezone.utc)
        new_start, new_end = None, None
        if (starts or starts_at) and status != logic.SCHEDULED:
            return False, "The start time can only change before the giveaway starts."
        if starts:
            tz = await self.user_tz(getattr(editor, "id", 0)) if editor is not None else "UTC"
            ok, when = logic.parse_start(starts, tz)
            if not ok:
                return False, "Write the start like `now`, `in 3h` or `sat 20:00`."
            starts_at = when or now
        if starts_at is not None:
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=timezone.utc)
            if starts_at > now + timedelta(seconds=5):
                problem = logic.start_problem(starts_at, now)
                if problem:
                    return False, problem
            old_start = gaw.get("starts_at") or now
            new_start = starts_at
            new_end = gaw["ends_at"] + (starts_at - old_start)
        if add_duration:
            delta = logic.parse_duration(add_duration)
            if not delta:
                return False, "Use a time like `+30m`, `-1h` or `+1d`."
            new_end = (new_end or gaw["ends_at"]) + delta
        if new_end is not None:
            begins = new_start or (gaw.get("starts_at") if status == logic.SCHEDULED else None) or now
            if new_end <= max(now, begins) + timedelta(seconds=logic.DURATION_MIN_S):
                return False, "That would end it in the past (or in under 30 seconds)."
            if new_end > begins + timedelta(seconds=logic.DURATION_MAX_S):
                return False, "Giveaways can run for at most 90 days."

        updated = await self.db.edit_giveaway(
            gid,
            prize=prize,
            winner_count=winners,
            ends_at=new_end,
            max_participants=max_participants or None,
            claim_info=claim_info,
            clear_max_participants=max_participants == 0,
            starts_at=new_start,
            roles=role_changes,
            min_points=min_points,
            min_account_age=min_account_age,
            min_server_age=min_server_age,
            ticket_multipliers=check.ticket_multipliers if ticket_multipliers is not None else None,
            custom_rules=check.custom_rules if custom_rules is not None else None,
        )
        if not updated:
            return False, "This giveaway just ended, so it wasn't changed."
        self._dashboard_changed(gaw.get("guild_id"))
        await self.render_card(gid, dict(updated))
        changed = [label for label, value in (
            ("prize", prize), ("winners", winners), ("time", new_end), ("member limit", max_participants),
            ("claim instructions", claim_info), ("start time", new_start), ("roles", role_changes or None),
            ("activity points", min_points), ("account age", min_account_age), ("days in the server", min_server_age),
            ("bonus entries", ticket_multipliers), ("rules", custom_rules),
        ) if value is not None]
        if new_start is not None:
            return True, f"Saved. It now starts <t:{ts(new_start)}:R> and ends <t:{ts(new_end)}:R>."
        return True, ("Saved: " + ", ".join(changed) + ".") if changed else "Nothing to change."

    async def user_tz(self, user_id: int) -> str:
        try:
            return await self.db.get_user_timezone(int(user_id)) or "UTC"
        except Exception:
            return "UTC"

    async def run_host_action(self, action: str, gid: int, guild_id: int, triggered_by: Optional[int] = None) -> Tuple[bool, str]:
        if action == "pause":
            return await self.pause_giveaway(gid, guild_id)
        if action == "resume":
            return await self.resume_giveaway(gid, guild_id)
        if action == "end":
            ok, msg, _ = await self.end_giveaway_now(gid, guild_id, triggered_by)
            return ok, msg
        if action == "cancel":
            return await self.cancel_giveaway(gid, guild_id)
        return False, "Unknown action."

    async def build_info_panel(self, gaw: Dict[str, Any], author_id: int, image: Optional[str] = None) -> GiveawayManagePanel:
        """The Manage panel for one giveaway (/giveaway info, the card's Manage button, the setup panel)."""
        stats = await GiveawayManagePanel.load_stats(self, int(gaw["giveaway_id"]))
        return GiveawayManagePanel(self, gaw, author_id, stats, image=image)

    async def open_manage_panel(self, interaction: discord.Interaction, gid: int) -> None:
        """Private Manage panel for the host and staff (a refusal card for everyone else)."""
        await _ack(interaction)
        gaw = await self._load_managed(interaction, gid, "giveaway info")
        if gaw is None:
            return
        file = await picture("strip", "manage", display_prize(gaw), f"Giveaway {gid}", gid,
                             filename=f"giveaway_{gid}_manage.png")
        panel = await self.build_info_panel(gaw, interaction.user.id, image=file.filename if file else None)
        await interaction.followup.send(view=panel, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                                        **({"file": file} if file else {}))

    async def handle_manage(self, interaction: discord.Interaction, gid: int) -> None:
        """The gear button on a giveaway card."""
        from utils.command_gate import blacklist_reason

        if blacklist_reason(interaction):
            return await send_result(interaction, blacklist_reason(interaction), ok=False)
        if interaction.guild_id is not None:
            allowed, reason = await CommandGate.check_component(self.bot, interaction, MODULE)
            if allowed and getattr(self.bot, "guild_registry", None) and \
                    not await self.bot.guild_registry.is_config_active(interaction.guild_id, MODULE):
                allowed, reason = False, "Giveaways are turned off in this server."
            if not allowed:
                return await send_result(interaction, reason or "Giveaways are turned off here.", ok=False)
        await self.open_manage_panel(interaction, gid)

    async def handle_reroll_button(self, interaction: discord.Interaction, gid: int) -> None:
        """Reroll on a winners card: the same panel as /giveaway reroll."""
        await _ack(interaction)
        from utils.command_gate import blacklist_reason

        if blacklist_reason(interaction):
            return await send_result(interaction, blacklist_reason(interaction), ok=False)
        if interaction.guild_id is not None:
            allowed, reason = await CommandGate.check_component(self.bot, interaction, MODULE)
            if allowed and getattr(self.bot, "guild_registry", None) and \
                    not await self.bot.guild_registry.is_config_active(interaction.guild_id, MODULE):
                allowed, reason = False, "Giveaways are turned off in this server."
            if not allowed:
                return await send_result(interaction, reason or "Giveaways are turned off here.", ok=False)
        gaw = await self._load_managed(interaction, gid, "giveaway reroll")
        if gaw is None:
            return
        await self._send_reroll_panel(interaction, gaw)

    async def _send_reroll_panel(self, interaction: discord.Interaction, gaw: Dict[str, Any]) -> None:
        if gaw.get("giveaway_type") == logic.SPLIT_OR_STEAL:
            return await send_result(interaction, "Split or Steal giveaways can't be rerolled.", ok=False)
        if gaw["status"] != "ended":
            return await send_result(interaction, "You can only reroll a giveaway that has ended.", ok=False)
        names = {}
        for w in json_list(gaw.get("winners")):
            names[int(w)] = person_name(self.bot, interaction.guild, w)
        await interaction.followup.send(view=RerollPanel(self, gaw, interaction.user.id, names), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def _load_managed(self, interaction: discord.Interaction, gid: int, key: str) -> Optional[Dict[str, Any]]:
        """Fetch a giveaway in this server and check the caller may manage it (host-aware)."""
        row = await self.db.get_giveaway(gid)
        if not row or row["guild_id"] != interaction.guild_id:
            await send_result(interaction, f"There's no giveaway {gid} in this server.", ok=False)
            return None
        gaw = dict(row)
        ok, reason = self._can_manage(interaction.user, gaw, key)
        if not ok:
            await send_result(interaction, reason or "Only the host and staff can manage this giveaway.", ok=False)
            return None
        return gaw

    # =========================================================================
    # Background loop
    # =========================================================================

    @tasks.loop(seconds=15)
    async def giveaway_check_loop(self):
        if not self.db:
            return
        try:
            for r in await self.db.get_due_scheduled_giveaways():
                # configGate OFF: scheduled giveaways wait and start once it's back on.
                if await self.bot.guild_registry.is_config_active(r["guild_id"], MODULE):
                    await self.start_scheduled_giveaway(r["giveaway_id"])
            for r in await self.db.get_due_giveaway_ids():
                # configGate OFF pauses draws; overdue giveaways draw once it's back on.
                if await self.bot.guild_registry.is_config_active(r["guild_id"], MODULE):
                    await self.conclude_giveaway(r["giveaway_id"])
            for r in await self.db.get_expired_decision_giveaways():
                if await self.bot.guild_registry.is_config_active(r["guild_id"], MODULE):
                    await self.resolve_split_steal(r["giveaway_id"])
        except Exception as e:
            logger.error(f"Giveaway loop error: {e}", exc_info=True)
            try:
                from utils.error_logger import ErrorLogger

                await ErrorLogger.log_error(bot=self.bot, error=e, context="Giveaway Background Loop")
            except Exception:
                pass

    @giveaway_check_loop.before_loop
    async def _before_loop(self):
        await self.bot.wait_until_ready()

    # =========================================================================
    # Slash commands
    # =========================================================================

    @app_commands.command(name="setup", description="Turn giveaways on or off and see what's running")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway setup")
    async def giveaway_setup_cmd(self, interaction: discord.Interaction) -> None:
        """Open the giveaways setup panel (public; results are sent ephemerally)."""
        if not self.db:
            from utils.modules.panel import send_result

            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        await GiveawaySetupPanel.open(interaction, self.bot)

    @app_commands.command(name="create", description="Start a giveaway now or schedule it")
    @command_cooldown(1, 3.0)
    @app_commands.describe(channel="Where to post it (defaults to this channel)", ping_role="Role to ping when it starts")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway create")
    async def giveaway_create(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None, ping_role: Optional[discord.Role] = None):
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            return await send_result(interaction, "Giveaways need a text channel.", ok=False)
        mine = target.permissions_for(interaction.user)
        if not (mine.view_channel and mine.send_messages):
            return await send_result(interaction, f"You can't post in {target.mention}.", ok=False)
        if ping_role is not None and not can_mention_role(interaction.user, ping_role, target):
            return await send_result(interaction, f"You can't ping {ping_role.mention} yourself, so Dexel won't ping it for you.", ok=False)
        await interaction.response.send_modal(GiveawayInitialModal(self, target, ping_role))

    @app_commands.command(name="edit", description="Change a scheduled or running giveaway")
    @command_cooldown(1, 3.0)
    @app_commands.describe(
        giveaway_id="Giveaway ID",
        prize="New prize",
        add_duration="Add or remove time, e.g. +30m or -1h",
        winners="New number of winners",
        max_participants="New member limit (0 removes it)",
        claim_info="New claim instructions",
    )
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway edit")
    async def giveaway_edit(self, interaction: discord.Interaction, giveaway_id: int,
                            prize: Optional[app_commands.Range[str, 1, logic.PRIZE_MAX]] = None,
                            add_duration: Optional[str] = None,
                            winners: Optional[app_commands.Range[int, logic.WINNERS_MIN, logic.WINNERS_MAX]] = None,
                            max_participants: Optional[app_commands.Range[int, 0, logic.PARTICIPANTS_MAX]] = None,
                            claim_info: Optional[app_commands.Range[str, 1, logic.CLAIM_INFO_MAX]] = None):
        await interaction.response.defer(ephemeral=True)
        gaw = await self._load_managed(interaction, giveaway_id, "giveaway edit")
        if gaw is None:
            return
        ok, msg = await self.edit_giveaway_fields(gaw, editor=interaction.user, prize=prize, winners=winners,
                                                  add_duration=add_duration, max_participants=max_participants,
                                                  claim_info=claim_info)
        await send_result(interaction, msg, ok)

    @app_commands.command(name="pause", description="Pause a giveaway and freeze its timer")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="Giveaway ID")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway pause")
    async def giveaway_pause(self, interaction: discord.Interaction, giveaway_id: int):
        await interaction.response.defer(ephemeral=True)
        if await self._load_managed(interaction, giveaway_id, "giveaway pause"):
            ok, msg = await self.pause_giveaway(giveaway_id, interaction.guild_id)
            await send_result(interaction, msg, ok)

    @app_commands.command(name="resume", description="Resume a paused giveaway")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="Giveaway ID")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway resume")
    async def giveaway_resume(self, interaction: discord.Interaction, giveaway_id: int):
        await interaction.response.defer(ephemeral=True)
        if await self._load_managed(interaction, giveaway_id, "giveaway resume"):
            ok, msg = await self.resume_giveaway(giveaway_id, interaction.guild_id)
            await send_result(interaction, msg, ok)

    @app_commands.command(name="info", description="Manage a giveaway: stats, edit, pause, end, reroll or cancel")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="Giveaway ID")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway info")
    async def giveaway_info(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.open_manage_panel(interaction, giveaway_id)

    @app_commands.command(name="end", description="End a giveaway now and draw winners")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="Giveaway ID")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway end")
    async def giveaway_end(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        gaw = await self._load_managed(interaction, giveaway_id, "giveaway end")
        if gaw is None:
            return
        ok, msg, _ = await self.end_giveaway_now(giveaway_id, interaction.guild_id, interaction.user.id)
        await send_result(interaction, msg, ok)

    @app_commands.command(name="reroll", description="Replace winners of an ended giveaway")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="Giveaway ID")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway reroll")
    async def giveaway_reroll(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        gaw = await self._load_managed(interaction, giveaway_id, "giveaway reroll")
        if gaw is None:
            return
        await self._send_reroll_panel(interaction, gaw)

    @app_commands.command(name="cancel", description="Cancel a giveaway without drawing winners")
    @command_cooldown(1, 3.0)
    @app_commands.describe(giveaway_id="Giveaway ID")
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway cancel")
    async def giveaway_cancel(self, interaction: discord.Interaction, giveaway_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        gaw = await self._load_managed(interaction, giveaway_id, "giveaway cancel")
        if gaw is None:
            return
        ok, msg = await self.cancel_giveaway(giveaway_id, interaction.guild_id)
        await send_result(interaction, msg, ok)

    @app_commands.command(name="list", description="List running and paused giveaways in this server")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    @require_perm(MODULE, "giveaway list")
    async def giveaway_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        gaws = [dict(g) for g in await self.db.get_active_giveaways(interaction.guild_id, include_paused=True, include_decision_pending=True)]
        file = await picture("strip", "list", interaction.guild.name if interaction.guild else "Giveaways",
                             f"{len(gaws)} running" if gaws else "Nothing running", filename="giveaways_list.png")
        image = file.filename if file else None
        if not gaws:
            return await interaction.followup.send(view=card(
                "Giveaways", ui.empty_hint("Nothing is running right now. Staff start one with `/giveaway create`."),
                emoji="gift", image=image), **({"file": file} if file else {}))
        counts = await self.db.get_giveaway_entry_counts([g["giveaway_id"] for g in gaws])
        lines: List[str] = []
        for g in gaws:
            if g["status"] == "paused":
                tag = "paused"
            elif g["status"] == "decision_pending":
                tag = "finalists deciding"
            else:
                tag = f"ends <t:{ts(g['ends_at'])}:R>"
            kind = " (Split or Steal)" if g.get("giveaway_type") == logic.SPLIT_OR_STEAL else ""
            prize = display_prize({**g, "guild_id": interaction.guild_id})
            url = ui.jump_url({**g, "guild_id": interaction.guild_id})
            prize = f"[{prize}]({url})" if url else prize
            lines.append(f"**{g['giveaway_id']}:** {prize}{kind}, {logic.members_word(counts.get(g['giveaway_id'], 0))}, {tag}")
        # Never cut the list short: one card per piece.
        pieces, piece, size = [], [], 0
        for line in lines:
            if piece and size + len(line) + 48 > 3400:
                pieces.append(piece)
                piece, size = [], 0
            piece.append(line)
            size += len(line) + 48
        pieces.append(piece)
        for n, chunk in enumerate(pieces):
            title = "Giveaways" if len(pieces) == 1 else f"Giveaways ({n + 1} of {len(pieces)})"
            first = n == 0 and file is not None
            await interaction.followup.send(view=card(title, tree(chunk), emoji="gift", image=image if n == 0 else None),
                                            allowed_mentions=discord.AllowedMentions.none(), **({"file": file} if first else {}))


async def setup(bot: commands.Bot):
    await bot.add_cog(Giveaway(bot))
