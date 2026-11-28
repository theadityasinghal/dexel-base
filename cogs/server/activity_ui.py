"""`/activity setup` panel on the setup toolkit (utils/modules/panel.py).

Settings (window, level-up posts, message) come from the `activity` ModuleSpec through
`db.get_module_config` / `update_module_config`. Reward roles, blacklists and multipliers live in their
own tables and are edited here through the cog and the activity mixin. Every reload also refreshes the
in-memory activity cache (utils/activity_cache.py) so the listeners see the change at once.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from utils.activity_cache import activity_cache
from utils.modules.panel import SetupPanel, send_result, settings_grid, tree
from utils.modules.specs.activity import (
    DEFAULT_ROLE_GAIN_MESSAGE,
    DEFAULT_WINDOW_DAYS,
    LEVELUP_PERMS,
    tier_role_problems,
)
from utils.modules.stage import missing_channel_perms
from utils.ui import COLOR_DEFAULT, ModernModal, confirm_in_place, empty_hint, icon_button, nav_row, toggle_button

logger = logging.getLogger("dexel.activity_ui")

MULT_MIN, MULT_MAX = 0.1, 5.0
BASE_MULTS = (("base", "Base"), ("text", "Text"), ("voice", "Voice"))


def _values(interaction: discord.Interaction) -> List[str]:
    data = interaction.data if isinstance(interaction.data, dict) else {}
    return list(data.get("values", []) or [])


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _x(value: Any) -> str:
    return f"{float(value):g}x"


# ==========================================
# MODALS
# ==========================================

class RolePointsModal(ModernModal):
    """Points a reward role needs; saving an existing tier updates it."""

    def __init__(self, panel: "ActivitySetupPanel", role: discord.Role):
        super().__init__(title=f"Points for @{role.name}"[:45])
        self.panel, self.role = panel, role
        current = activity_cache.role_tiers.get(role.guild.id, {}).get(role.id)
        self.points = discord.ui.TextInput(label="Points needed", placeholder="e.g. 100", max_length=8,
                                           default=str(current) if current else None)
        self.add_item(self.points)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = self.panel.bot.get_cog("activity")
        if cog is None:
            await send_result(interaction, "Activity isn't loaded right now. Try again in a moment.", ok=False)
            return
        ok, msg = await cog.set_role_tier(self.panel.guild, self.role, self.points.value.strip(), interaction.user)
        if not ok:
            await send_result(interaction, msg, ok=False)
            return
        await self.panel.done(interaction, f"{msg} Members get it once they reach that.")


class MultiplierModal(ModernModal):
    def __init__(self, panel: "ActivitySetupPanel", target_id: int, name: str, mult_type: str, current: float = 1.0):
        super().__init__(title=f"Multiplier for {name}"[:45])
        self.panel, self.target_id, self.name, self.mult_type = panel, target_id, name, mult_type
        self.value = discord.ui.TextInput(label=f"Multiplier ({MULT_MIN:g} to {MULT_MAX:g}, 1 resets)",
                                          placeholder="e.g. 1.5", max_length=6, default=f"{current:g}")
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.value.value.strip().lower().replace("x", "")
        try:
            value = float(raw)
        except ValueError:
            await send_result(interaction, "Enter a number like 1.5, or 1 to reset.", ok=False)
            return
        if value != 1.0 and not (MULT_MIN <= value <= MULT_MAX):
            await send_result(interaction, f"Multipliers go from {MULT_MIN:g}x to {MULT_MAX:g}x. Enter 1 to reset.", ok=False)
            return
        await set_multiplier(self.panel.bot, self.panel.guild.id, self.target_id, self.mult_type, value)
        text = f"{self.name} reset to 1x." if value == 1.0 else f"{self.name} set to {_x(value)}."
        await self.panel.done(interaction, text)


# ==========================================
# SERVICES (tables outside the spec)
# ==========================================

def _sync_caches(bot: Any, guild_id: int) -> None:
    from utils.config_cache import ConfigCacheManager

    activity_cache.invalidate_leaderboard_cache(guild_id)
    ConfigCacheManager.invalidate_guild(bot, guild_id, "activity")


async def set_multiplier(bot: Any, guild_id: int, target_id: int, mult_type: str, value: float) -> None:
    """Stores a multiplier (1.0 removes it) and updates the activity cache."""
    db = bot.db_manager
    mults = activity_cache.multipliers[guild_id]
    bucket = {"channel": "channels", "role": "roles"}.get(mult_type)
    if value == 1.0:
        await db.remove_activity_multiplier(guild_id, target_id, mult_type)
        if bucket:
            mults[bucket].pop(target_id, None)
        else:
            mults[mult_type] = 1.0
    else:
        await db.add_activity_multiplier(guild_id, target_id, mult_type, value)
        if bucket:
            mults[bucket][target_id] = value
        else:
            mults[mult_type] = value
    _sync_caches(bot, guild_id)


async def toggle_blacklist(bot: Any, guild_id: int, target_id: int, kind: str) -> bool:
    """Adds or removes one blacklist entry; returns True when it is now blacklisted."""
    key = {"channel": "channels", "text_role": "text_roles", "vc_role": "vc_roles"}[kind]
    entries = activity_cache.blacklists[guild_id][key]
    if target_id in entries:
        await bot.db_manager.remove_activity_blacklist(guild_id, target_id, kind)
        entries.discard(target_id)
        now = False
    else:
        await bot.db_manager.add_activity_blacklist(guild_id, target_id, kind)
        entries.add(target_id)
        now = True
    _sync_caches(bot, guild_id)
    return now


def format_levelup_message(template: str, member: discord.Member, guild: discord.Guild, role_name: str,
                           role_mention: str, old_role: str, points: str, window: Any) -> str:
    values = {
        "user": member.mention, "username": member.display_name, "role": role_name, "role_name": role_name,
        "role_mention": role_mention, "old_role": old_role, "server": guild.name, "guild": guild.name,
        "points": points, "window": str(window),
    }
    for key, val in values.items():
        template = template.replace("{{" + key + "}}", val).replace("{" + key + "}", val)
    return template


# ==========================================
# PANEL
# ==========================================

class ActivitySetupPanel(SetupPanel):
    module = "activity"
    title = "Activity"
    about = (
        "Members earn points for messages and time in voice, counted over a rolling window.",
        "Reward roles are given automatically once a member reaches their points.",
        "Level-ups can be announced in DMs, a channel, or where the member was active.",
        "Blacklists skip channels or roles. Multipliers make some count more.",
        "`/activity leaderboard`, `/activity graph` and `/activity roles` show the results.",
    )

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any]):
        self.bl_role_id: Optional[int] = None
        super().__init__(bot, author_id, guild, cfg)

    # --- data ---
    @property
    def tiers(self) -> List[tuple]:
        return sorted(activity_cache.role_tiers.get(self.guild.id, {}).items(), key=lambda x: x[1], reverse=True)

    @property
    def blacklists(self) -> Dict[str, Any]:
        return activity_cache.blacklists[self.guild.id]

    @property
    def mults(self) -> Dict[str, Any]:
        return activity_cache.multipliers[self.guild.id]

    async def reload(self) -> None:
        await super().reload()
        activity_cache.set_guild_settings(self.guild.id, self.cfg)

    def _roles_problem(self) -> Optional[str]:
        tiers = self.tiers
        if not tiers:
            return None
        me = self.guild.me
        if me is None or not me.guild_permissions.manage_roles:
            return "Dexel needs Manage Roles to give them."
        above = tier_role_problems(self.guild, [rid for rid, _ in tiers])
        if above:
            return f"Move Dexel's role above {', '.join(above)} in Server Settings > Roles."
        return None

    def _days(self) -> int:
        return int(self.cfg.get("activity_window_days") or DEFAULT_WINDOW_DAYS)

    def _places(self) -> str:
        c = self.cfg
        places = []
        if c.get("notify_dm"):
            places.append("DMs")
        if c.get("notify_dedicated_channel"):
            ch = c.get("dedicated_channel_id")
            places.append(f"<#{ch}>" if ch else "a channel (not picked yet)")
        if c.get("notify_current_channel"):
            places.append("where the member was active")
        return ", ".join(places) if places else "Off"

    # --- pages ---
    def status(self) -> str:
        if not self.cfg.get("enabled"):
            return "**Activity is off.** Turn it on to start counting messages and voice time."
        problem = self._roles_problem()
        if problem:
            return f"**Dexel can't give the reward roles.** {problem}"
        n = len(self.tiers)
        roles = f" {_plural(n, 'reward role')} can be earned." if n else " Add reward roles under Roles."
        return f"**Activity is on.** Members earn points over a rolling {self._days()}-day window.{roles}"

    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        return [
            self.page_button("Settings", "settings", "settings", discord.ButtonStyle.primary),
            self.gate_button(),
            self.page_button("Roles", "trophy", "roles"),
            self.more_button(),
        ]

    def page_settings(self) -> List[Any]:
        bl = self.blacklists
        n_roles = len(bl["text_roles"] | bl["vc_roles"])
        m = self.mults
        extra = len(m["channels"]) + len(m["roles"])
        mult_value = f"Base {_x(m.get('base', 1.0))}, text {_x(m.get('text', 1.0))}, voice {_x(m.get('voice', 1.0))}"
        if extra:
            mult_value += f", {extra} more"
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Rolling window", f"{self._days()} days", self.edit_button("activity_window_days")),
                ("Level-up posts", self._places(), self.page_button("Open", "megaphone", "announcements")),
                ("Blacklist", f"{_plural(len(bl['channels']), 'channel')}, {_plural(n_roles, 'role')}",
                 self.page_button("Open", "ban", "blacklist")),
                ("Multipliers", mult_value, self.page_button("Open", "boost", "multipliers")),
            ]),
            discord.ui.Separator(visible=True),
            self.nav_row(),
        ]

    def page_roles(self) -> List[Any]:
        tiers = self.tiers
        problem = self._roles_problem()
        if problem:
            status = f"**Dexel can't give the reward roles.** {problem}"
        elif tiers:
            status = f"**{_plural(len(tiers), 'reward role')}.** Members get them as they reach the points."
        else:
            status = "**No reward roles yet.** Pick a role below so active members earn it."
        if tiers:
            lines = [f"<@&{rid}>: {req:,} points" if self.guild.get_role(rid) else f"Deleted role: {req:,} points"
                     for rid, req in tiers]
            listing = discord.ui.TextDisplay(("**Reward roles**\n" + tree(lines))[:3800])
        else:
            listing = discord.ui.TextDisplay(empty_hint("Pick a role below, then enter the points it needs."))

        add = discord.ui.RoleSelect(placeholder="Add a reward role, or pick one to change its points")
        add.callback = self._on_add_tier
        items: List[Any] = [
            self.header(status, page="Roles"),
            listing,
            *settings_grid([
                ("Remove lower reward roles",
                 "On: members keep only their highest reward role" if self.cfg.get("remove_old_roles")
                 else "Off: members keep every reward role they earned",
                 self.edit_button("remove_old_roles")),
            ]),
            discord.ui.Separator(visible=True),
            nav_row(add),
        ]
        if tiers:
            options = []
            for rid, req in tiers[:25]:
                role = self.guild.get_role(rid)
                options.append(discord.SelectOption(label=(role.name if role else f"Deleted role {rid}")[:100],
                                                    value=str(rid), description=f"{req:,} points"[:100]))
            remove = discord.ui.Select(placeholder="Remove a reward role", options=options)
            remove.callback = self._on_remove_tier
            items.append(nav_row(remove))
        items.append(nav_row(icon_button("Sync roles now", "refresh", callback=self._on_sync, disabled=not tiers)))
        items.append(self.nav_row())
        return items

    def page_announcements(self) -> List[Any]:
        c = self.cfg
        ch = c.get("dedicated_channel_id")
        if c.get("notify_dedicated_channel"):
            channel_value = f"On in <#{ch}>" if ch else "On, but no channel is picked"
        else:
            channel_value = "Off"
        message = str(c.get("role_gain_message") or DEFAULT_ROLE_GAIN_MESSAGE)
        status = (f"**Level-ups are announced in {self._places()}.**" if self._places() != "Off"
                  else "**Level-ups are not announced.** Members still get their reward roles.")
        return [
            self.header(status, page="Level-up posts"),
            *settings_grid([
                ("DMs", self.fmt("notify_dm"), self.edit_button("notify_dm")),
                ("Level-up channel", channel_value, self.edit_button("notify_dedicated_channel")),
                ("Where the member was active", self.fmt("notify_current_channel"),
                 self.edit_button("notify_current_channel")),
                ("Message", f"`{message[:300]}`", self.edit_button("role_gain_message")),
            ]),
            discord.ui.Separator(visible=True),
            self._announce_channel_select(),
            nav_row(icon_button("Send a test", "test", callback=self._on_test)),
            self.nav_row(),
        ]

    def _announce_channel_select(self) -> discord.ui.ActionRow:
        ch = self.cfg.get("dedicated_channel_id")
        select = discord.ui.ChannelSelect(
            placeholder="Level-up channel", channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0, max_values=1, default_values=[discord.Object(id=ch)] if ch else [],
        )

        async def on_select(interaction: discord.Interaction) -> None:
            ids = [int(v) for v in _values(interaction)]
            if ids:
                await self.save(interaction, f"Level-ups now post in <#{ids[0]}>.",
                                dedicated_channel_id=ids[0], notify_dedicated_channel=True)
            else:
                await self.save(interaction, "Level-up channel cleared. Channel posts are off.",
                                dedicated_channel_id=None, notify_dedicated_channel=False)
        select.callback = on_select
        return nav_row(select)

    def page_blacklist(self) -> List[Any]:
        bl = self.blacklists
        total = len(bl["channels"]) + len(bl["text_roles"]) + len(bl["vc_roles"])
        status = (f"**{total} blacklist {'entry' if total == 1 else 'entries'}.** These earn fewer or no points."
                  if total else "**Nothing is blacklisted.** Every channel and role earns points.")

        def ids(fmt: str, values) -> str:
            return ", ".join(fmt.format(v) for v in sorted(values)) or "None"

        chan = discord.ui.ChannelSelect(placeholder="Add or remove a channel (earns no points)")
        chan.callback = self._on_black_channel
        role = discord.ui.RoleSelect(placeholder="Pick a role to change what it earns",
                                     default_values=[discord.Object(id=self.bl_role_id)] if self.bl_role_id else [])
        role.callback = self._on_black_role
        items: List[Any] = [
            self.header(status, page="Blacklist"),
            discord.ui.TextDisplay(tree([
                f"**Channels** (no points at all): {ids('<#{}>', bl['channels'])}",
                f"**Roles that skip text points**: {ids('<@&{}>', bl['text_roles'])}",
                f"**Roles that skip voice points**: {ids('<@&{}>', bl['vc_roles'])}",
            ])[:3800]),
            discord.ui.Separator(visible=True),
            nav_row(chan),
            nav_row(role),
        ]
        if self.bl_role_id:
            items.append(nav_row(
                toggle_button("Skip text", self.bl_role_id in bl["text_roles"], self._on_skip_text),
                toggle_button("Skip voice", self.bl_role_id in bl["vc_roles"], self._on_skip_voice),
            ))
        items.append(self.nav_row())
        return items

    def page_multipliers(self) -> List[Any]:
        m = self.mults

        def listing(fmt: str, values: Dict[int, float]) -> str:
            return ", ".join(f"{fmt.format(k)} {_x(v)}" for k, v in values.items()) or "None"

        def base_button(key: str, label: str) -> discord.ui.Button:
            async def open_modal(interaction: discord.Interaction) -> None:
                await interaction.response.send_modal(MultiplierModal(self, 0, label, key, float(m.get(key, 1.0))))
            return icon_button("Edit", "edit", callback=open_modal)

        chan = discord.ui.ChannelSelect(placeholder="Set a channel multiplier")
        chan.callback = self._on_mult_channel
        role = discord.ui.RoleSelect(placeholder="Set a role multiplier")
        role.callback = self._on_mult_role
        return [
            self.header(f"**Base {_x(m.get('base', 1.0))}, text {_x(m.get('text', 1.0))}, voice "
                        f"{_x(m.get('voice', 1.0))}.** Role and channel multipliers stack on top. Changes count from now "
                        f"on; points already earned stay as they are.", page="Multipliers"),
            *settings_grid([(label, _x(m.get(key, 1.0)), base_button(key, label)) for key, label in BASE_MULTS]),
            discord.ui.TextDisplay(tree([
                f"**Channels**: {listing('<#{}>', m['channels'])}",
                f"**Roles** (highest counts): {listing('<@&{}>', m['roles'])}",
                "Example: base 1x, text 2x and a 1.5x role make each message worth 3 points.",
            ])[:3800]),
            discord.ui.Separator(visible=True),
            nav_row(chan),
            nav_row(role),
            self.nav_row(),
        ]

    # --- wording ---
    def describe_change(self, key: str) -> str:
        on = bool(self.cfg.get(key))
        if key == "activity_window_days":
            return f"Rolling window set to {self._days()} days."
        if key == "remove_old_roles":
            return ("Members now keep only their highest reward role." if on
                    else "Members now keep every reward role they earn.")
        if key == "notify_dm":
            return f"Level-up DMs are {'on' if on else 'off'}."
        if key == "notify_dedicated_channel":
            if on and not self.cfg.get("dedicated_channel_id"):
                return "Channel posts are on. Pick the level-up channel below."
            return f"Level-up channel posts are {'on' if on else 'off'}."
        if key == "notify_current_channel":
            return f"Posts where the member was active are {'on' if on else 'off'}."
        if key == "role_gain_message":
            return "Level-up message saved. Press Send a test to see it."
        return super().describe_change(key)

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        channel_id = values.get("dedicated_channel_id")
        if not channel_id:
            return
        missing = missing_channel_perms(self.guild, self.guild.get_channel(int(channel_id)), LEVELUP_PERMS)
        if missing:
            await send_result(
                interaction,
                f"Dexel can't post in <#{channel_id}> yet. Missing: {', '.join(p.label for p in missing)}. "
                "1-click setup can fix this.",
                ok=False,
            )

    # --- callbacks: roles ---
    async def _on_add_tier(self, interaction: discord.Interaction) -> None:
        values = _values(interaction)
        role = self.guild.get_role(int(values[0])) if values else None
        cog = self.bot.get_cog("activity")
        if role is None or cog is None:
            await send_result(interaction, "That role or the activity module isn't available right now.", ok=False)
            return
        problem = cog.check_role_tier(self.guild, role, 1, interaction.user)
        if problem:
            await send_result(interaction, problem, ok=False)
            return
        await interaction.response.send_modal(RolePointsModal(self, role))

    async def _on_remove_tier(self, interaction: discord.Interaction) -> None:
        values = _values(interaction)
        if not values:
            return
        role_id = int(values[0])
        cog = self.bot.get_cog("activity")
        if not await confirm_in_place(interaction, f"Members stop earning <@&{role_id}>. Members who have it keep it.",
                                      confirm_label="Remove", title="Remove this reward role?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        if cog is None:
            await self.done(interaction, "Activity isn't loaded right now. Try again in a moment.", ok=False)
            return
        ok, msg = await cog.remove_role_tier(self.guild, role_id)
        await self.done(interaction, msg, ok)

    async def _on_sync(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        cog = self.bot.get_cog("activity")
        if cog is None:
            await send_result(interaction, "Activity isn't loaded right now. Try again in a moment.", ok=False)
            return
        await cog.audit_guild_roles(self.guild)
        await self.done(interaction, "Reward roles checked for every member.")

    # --- callbacks: level-ups ---
    async def _on_test(self, interaction: discord.Interaction) -> None:
        from utils.image_generator import ImageGenerator

        await interaction.response.defer(ephemeral=True)
        member = interaction.user if isinstance(interaction.user, discord.Member) else self.guild.get_member(interaction.user.id)  # cache-ok: interaction author
        if member is None:
            await send_result(interaction, "Couldn't load your member profile for the test.", ok=False)
            return
        tiers = sorted(activity_cache.role_tiers.get(self.guild.id, {}).items(), key=lambda x: x[1])
        role = self.guild.get_role(tiers[-1][0]) if tiers else None
        old = self.guild.get_role(tiers[0][0]) if len(tiers) > 1 else None
        new_name = role.name if role else "Active Member"
        old_name = old.name if old else "Novice"
        color = role.color.value if role and role.color.value else COLOR_DEFAULT
        card = await ImageGenerator().generate_levelup_card(
            member, old_tier_name=old_name, new_tier_name=new_name,
            points=activity_cache.get_user_total_points(self.guild.id, member.id, self._days()) or 250.0,
            accent_color=f"#{int(color):06X}",
        )
        text = format_levelup_message(
            str(self.cfg.get("role_gain_message") or DEFAULT_ROLE_GAIN_MESSAGE), member, self.guild, new_name,
            role.mention if role else f"@{new_name}", old_name, "250", self._days(),
        )
        await interaction.followup.send(content=f"**Test level-up post**\n{text}"[:2000],
                                        file=discord.File(card, filename="levelup_preview.png"), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    # --- callbacks: blacklist ---
    async def _on_black_channel(self, interaction: discord.Interaction) -> None:
        values = _values(interaction)
        if not values:
            return
        cid = int(values[0])
        now = await toggle_blacklist(self.bot, self.guild.id, cid, "channel")
        await self.done(interaction, f"<#{cid}> {'earns no points now' if now else 'earns points again'}.")

    async def _on_black_role(self, interaction: discord.Interaction) -> None:
        values = _values(interaction)
        self.bl_role_id = int(values[0]) if values else None
        self.render()
        await self._edit(interaction)

    async def _toggle_role(self, interaction: discord.Interaction, kind: str, source: str) -> None:
        if not self.bl_role_id:
            await send_result(interaction, "Pick a role first.", ok=False)
            return
        now = await toggle_blacklist(self.bot, self.guild.id, self.bl_role_id, kind)
        await self.done(interaction, f"<@&{self.bl_role_id}> {'no longer earns' if now else 'earns'} {source} points"
                                     f"{'' if now else ' again'}.")

    async def _on_skip_text(self, interaction: discord.Interaction) -> None:
        await self._toggle_role(interaction, "text_role", "text")

    async def _on_skip_voice(self, interaction: discord.Interaction) -> None:
        await self._toggle_role(interaction, "vc_role", "voice")

    # --- callbacks: multipliers ---
    async def _on_mult_channel(self, interaction: discord.Interaction) -> None:
        values = _values(interaction)
        if not values:
            return
        cid = int(values[0])
        ch = self.guild.get_channel(cid)
        name = f"#{ch.name}" if ch else "that channel"
        await interaction.response.send_modal(
            MultiplierModal(self, cid, name, "channel", float(self.mults["channels"].get(cid, 1.0))))

    async def _on_mult_role(self, interaction: discord.Interaction) -> None:
        values = _values(interaction)
        if not values:
            return
        rid = int(values[0])
        role = self.guild.get_role(rid)
        name = f"@{role.name}" if role else "that role"
        await interaction.response.send_modal(
            MultiplierModal(self, rid, name, "role", float(self.mults["roles"].get(rid, 1.0))))


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
