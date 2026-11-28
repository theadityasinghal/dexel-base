"""`/dehoist` setup panel, built on utils.modules.panel: settings, scan, clean everyone, clean one member."""

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from utils.autolog_dispatcher import AutoLogDispatcher
from utils.dehoist_helper import check_member_dehoistable, dehoist_one, scan_hoisted
from utils.modules.panel import SetupPanel, send_result, settings_grid, tree
from utils.modules.specs.dehoist import MODES
from utils.modules.stage import missing_guild_perms
from utils.ui import (
    COLOR_DEFAULT,
    ModernModal,
    ModernV2LayoutView,
    confirm_in_place,
    create_v2_card_container,
    icon_button,
    nav_row,
)
from utils.members import ensure_chunked, resolve_member

logger = logging.getLogger("dexel.dehoist")

RENAME_DELAY = 1.2   # seconds between renames in a batch (stays under Discord's rate limits)


def _readable(reason: str, guild: discord.Guild) -> str:
    """Skip reasons mention exempt roles; show their names so the public panel never pings."""
    def role(m: "re.Match[str]") -> str:
        r = guild.get_role(int(m.group(1))) if hasattr(guild, "get_role") else None
        return f"@{r.name}" if r else "an exempt role"
    return re.sub(r"<@&(\d+)>", role, reason or "").rstrip(".")


def _code(text: str) -> str:
    return f"`{str(text).replace('`', '')}`" if text else "None"


async def _chunk(guild: discord.Guild) -> None:
    await ensure_chunked(guild)


class DehoistMemberModal(ModernModal, title="Dehoist a member"):
    member_input = discord.ui.TextInput(label="Member ID or name", placeholder="123456789012345678 or username",
                                        max_length=64)
    nick_input = discord.ui.TextInput(label="New nickname (optional)", placeholder="Leave empty to clean the name",
                                      max_length=32, required=False)

    def __init__(self, panel: "DehoistSetupPanel"):
        super().__init__()
        self.panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = self.panel.guild
        query = self.member_input.value.strip()
        member: Optional[discord.Member] = None
        if query.isdigit():
            member = await resolve_member(guild, query)
        if member is None:
            await _chunk(guild)
            q = query.lower().lstrip("@")
            member = discord.utils.find(lambda m: q in (m.name.lower(), m.display_name.lower()), guild.members)  # cache-ok: loaded by _chunk
        if member is None:
            await send_result(interaction, f"No member here matches {_code(query[:40])}.", ok=False)
            return
        ok, msg, old, new = await dehoist_one(self.panel.bot, guild, member, interaction.user, self.panel.cfg,
                                              custom_nick=self.nick_input.value.strip() or None)
        if not ok:
            await send_result(interaction, _readable(msg, guild), ok=False)
            return
        old_s = discord.utils.escape_markdown(old)[:40]
        new_s = discord.utils.escape_markdown(new)[:40]
        await self.panel.done(interaction, f"Renamed {member.mention} from {old_s} to {new_s}.")


class DehoistSetupPanel(SetupPanel):
    module = "dehoist"
    title = "Dehoist"
    about = (
        "A hoisted name starts with a symbol like ! or . so it sorts to the top of the member list.",
        "While Dehoist is on, Dexel cleans these names when members join or change their name.",
        "Scan lists hoisted members now and can clean them all at once.",
        "Members with an exempt role, the owner and anyone above Dexel's role are skipped.",
    )

    def __init__(self, *args: Any, **kwargs: Any):
        # Extras must exist before SetupPanel.__init__ renders the first page.
        self.scan_results: Optional[Dict[str, Any]] = None
        self.batch: Optional[Dict[str, Any]] = None
        super().__init__(*args, **kwargs)

    # --- status ---
    def _can_rename(self) -> bool:
        return not missing_guild_perms(self.guild, ("manage_nicknames",))

    def status(self) -> str:
        if not self._can_rename():
            return "**Dexel can't rename members.** It needs Manage Nicknames. 1-click setup shows what to fix."
        if self.cfg.get("enabled"):
            return "**Dehoist is on.** Hoisted names are cleaned when members join or change their name."
        return "**Dehoist is off.** Turn it on to clean hoisted names automatically, or scan the server now."

    # --- pages ---
    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        return [
            self.page_button("Settings", "settings", "settings"),
            self.gate_button(),
            icon_button("Scan", "search", callback=self._open_scan),
            icon_button("Dehoist member", "user", callback=self._open_member_modal),
            self.more_button(),
        ]

    def page_settings(self) -> List[Any]:
        mode = self.cfg.get("action_mode") or "strip"
        other = "replace" if mode == "strip" else "strip"

        async def switch(interaction: discord.Interaction) -> None:
            await self.save(interaction, None, action_mode=other)

        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Mode", self.fmt("action_mode"), icon_button("Switch", "refresh", callback=switch)),
                ("Fallback name", _code(self.cfg.get("fallback_name")), self.edit_button("fallback_name")),
                ("Extra symbols", _code(self.cfg.get("custom_hoist_chars")), self.edit_button("custom_hoist_chars")),
                ("Ignore bots", self.fmt("ignore_bots"), self.edit_button("ignore_bots")),
                ("Log renames in AutoLog", self.fmt("log_actions"), self.edit_button("log_actions")),
                ("Exempt roles", self.fmt("exempt_roles"), None),
            ]),
            discord.ui.Separator(visible=True),
            self.role_select("exempt_roles", "Exempt roles (never renamed, up to 10)"),
            self.nav_row(),
        ]

    def page_scan(self) -> List[Any]:
        res = self.scan_results or scan_hoisted(self.guild, self.cfg)
        self.scan_results = res
        hoisted, manageable = res["total_hoisted"], res["manageable_count"]
        if hoisted == 0:
            status = "**No hoisted names found.** Nothing to clean right now."
        elif manageable:
            status = f"**{hoisted:,} hoisted names found.** Dexel can clean {manageable:,} of them."
        else:
            status = f"**{hoisted:,} hoisted names found.** Dexel can't rename any of them."
        lines = [
            f"Members scanned: {res['total_members']:,}",
            f"Hoisted: {hoisted:,}",
            f"Can be cleaned: {manageable:,}",
            f"Skipped: {res['unmanageable_count']:,}",
        ]
        top = res["char_distribution"].most_common(6)
        items: List[Any] = [
            self.header(status, page="Scan"),
            discord.ui.TextDisplay("**Results**\n" + tree(lines)),
        ]
        if top:
            items.append(discord.ui.TextDisplay(
                "**Most used symbols**\n" + " ".join(f"`{c.replace('`', '')}` {n}" for c, n in top)))
        reasons = list(res["unmanageable_reasons"].items())[:5]
        if reasons:
            items.append(discord.ui.TextDisplay(
                "**Why some are skipped**\n" + tree([f"{_readable(r, self.guild)}: {n}" for r, n in reasons])[:1500]))
        items += [
            discord.ui.Separator(visible=True),
            nav_row(
                icon_button(f"Dehoist {manageable:,} members", "users", discord.ButtonStyle.danger,
                            self._start_batch) if manageable else None,
                icon_button("Scan again", "refresh", callback=self._rescan),
            ),
            self.nav_row(),
        ]
        return items

    def page_progress(self) -> List[Any]:
        b = self.batch or {}
        done, total = b.get("index", 0), b.get("total", 0)
        lines = [f"Renamed: {b.get('renamed', 0):,}", f"Skipped: {b.get('skipped', 0):,}",
                 f"Failed: {b.get('failed', 0):,}"]
        if not b.get("finished"):
            return [
                self.header(f"**Renaming members: {done:,} of {total:,}.** This goes slowly to stay under "
                            "Discord's rate limits. Stop ends it early.", page="Dehoist everyone"),
                discord.ui.TextDisplay(tree(lines)),
                discord.ui.Separator(visible=True),
                nav_row(icon_button("Stop", "stop", discord.ButtonStyle.danger, self._stop_batch,
                                    disabled=bool(b.get("stopped")))),
            ]
        status = ("**Stopped.** Members after that point kept their names." if b.get("stopped")
                  else "**Done.** Every member Dexel could rename was processed.")
        return [
            self.header(status, page="Dehoist everyone"),
            discord.ui.TextDisplay(tree(lines)),
            self.nav_row(),
        ]

    def describe_change(self, key: str) -> str:
        if key == "exempt_roles":
            n = len(self.cfg.get("exempt_roles") or [])
            return f"{n} exempt role{'s' if n != 1 else ''}." if n else "No exempt roles."
        if key == "custom_hoist_chars" and not self.cfg.get("custom_hoist_chars"):
            return "Extra symbols cleared. Only the standard symbols count."
        return super().describe_change(key)

    async def save(self, interaction: discord.Interaction, text: Optional[str], **values: Any) -> None:
        self.scan_results = None   # settings change what counts as hoisted
        await super().save(interaction, text, **values)

    # --- scan ---
    async def _open_scan(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await _chunk(self.guild)
        self.scan_results = scan_hoisted(self.guild, self.cfg)
        await self.go(interaction, "scan")

    async def _rescan(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await _chunk(self.guild)
        await self.reload()
        self.scan_results = scan_hoisted(self.guild, self.cfg)
        self.render()
        await self._edit(interaction)
        await send_result(interaction, f"Scanned {self.scan_results['total_members']:,} members.")

    async def _open_member_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(DehoistMemberModal(self))

    # --- batch ---
    def _targets(self) -> Dict[str, Any]:
        targets, skipped = [], 0
        for member in self.guild.members:  # cache-ok: callers run _chunk first
            hoisted, cleansed, skip = check_member_dehoistable(member=member, bot_member=self.guild.me, config=self.cfg)
            if hoisted:
                if skip:
                    skipped += 1
                elif cleansed:
                    targets.append((member, cleansed))
        return {"targets": targets, "skipped": skipped}

    async def _start_batch(self, interaction: discord.Interaction) -> None:
        if self.batch and not self.batch.get("finished"):
            await send_result(interaction, "A batch is already running.", ok=False)
            return
        if not self._can_rename():
            await send_result(interaction, "Dexel needs Manage Nicknames to rename members.", ok=False)
            return
        await _chunk(self.guild)
        found = self._targets()
        n = len(found["targets"])
        if not n:
            await send_result(interaction, "Nobody to rename right now.", ok=False)
            return
        secs = int(n * RENAME_DELAY)
        eta = f"about {secs} seconds" if secs < 60 else f"about {secs // 60} min"
        confirmed = await confirm_in_place(
            interaction,
            f"Dexel renames {n:,} members ({eta}). Members above Dexel's role or with an exempt role are skipped. "
            "You can stop it at any point.",
            confirm_label=f"Rename {n:,}",
        )
        if not confirmed:
            self.render()
            await interaction.edit_original_response(view=self)
            return
        self.batch = {"index": 0, "total": n, "renamed": 0, "skipped": found["skipped"], "failed": 0,
                      "stopped": False, "finished": False}
        self._stack.append(self.page)
        self.page = "progress"
        self.timeout = None   # a big server can take longer than the panel's normal timeout
        self.render()
        await interaction.edit_original_response(view=self)
        asyncio.create_task(self._run_batch(interaction, found["targets"]))

    async def _push(self, interaction: discord.Interaction) -> None:
        self.render()
        try:
            if self.message is not None:
                await self.message.edit(view=self)
            else:
                await interaction.edit_original_response(view=self)
        except discord.HTTPException:
            pass

    async def _run_batch(self, interaction: discord.Interaction, targets: List[Any]) -> None:
        b = self.batch
        user = interaction.user
        loop = asyncio.get_running_loop()
        last = loop.time()
        try:
            for i, (member, new_nick) in enumerate(targets, start=1):
                if b["stopped"]:
                    break
                b["index"] = i
                ok, _msg, _old, _new = await dehoist_one(
                    self.bot, self.guild, member, user, self.cfg, custom_nick=new_nick, log=False,
                    moderator_hierarchy=False, reason=f"Batch dehoist by {user} ({user.id})",
                )
                b["renamed" if ok else "failed"] += 1
                await asyncio.sleep(RENAME_DELAY)
                if i % 3 == 0 or loop.time() - last >= 4.0:
                    last = loop.time()
                    await self._push(interaction)
        except Exception:
            logger.warning("Batch dehoist failed", exc_info=True)
        b["finished"] = True
        self.timeout = 900.0
        self.scan_results = None
        await self._push(interaction)
        await send_result(interaction, f"{'Stopped. ' if b['stopped'] else ''}Renamed {b['renamed']:,} members"
                                       f" ({b['failed']:,} failed, {b['skipped']:,} skipped).",
                          ok=not b["failed"])
        await self._log_batch(user, b)

    async def _stop_batch(self, interaction: discord.Interaction) -> None:
        if self.batch:
            self.batch["stopped"] = True
        self.render()
        await self._edit(interaction)

    async def _log_batch(self, user: Any, b: Dict[str, Any]) -> None:
        if not b["renamed"]:
            return
        try:
            await self.db.add_mod_log(
                guild_id=self.guild.id, target_id=0, moderator_id=user.id, action_type="BATCH-DEHOIST",
                reason=f"Batch dehoisted {b['renamed']} member(s). Skipped: {b['skipped']}, Failed: {b['failed']}",
            )
        except Exception:
            pass
        if not self.cfg.get("log_actions", True):
            return
        card = create_v2_card_container(
            title="Batch dehoist",
            description=(f"**Moderator**: {user.mention} (`{user.id}`)\n"
                         + tree([f"Renamed: {b['renamed']:,}", f"Skipped: {b['skipped']:,}", f"Failed: {b['failed']:,}"])),
            accent_color=COLOR_DEFAULT,
        )
        view = ModernV2LayoutView()
        view.add_item(card)
        await AutoLogDispatcher.dispatch(self.bot, self.guild, "moderation", "automod", view)


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
