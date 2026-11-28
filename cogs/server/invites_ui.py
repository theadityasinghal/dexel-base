"""`/invites setup` panel on the setup toolkit (utils/modules/panel.py).

Settings come from the `invites` ModuleSpec. Milestone roles live in `invite_roles` and are edited here directly.
"""

import asyncio
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from utils.modules.panel import SetupPanel, _get_db, send_result, settings_grid, tree
from utils.modules.specs.invites import can_read_invites
from utils.ui import ModernModal, confirm_in_place, empty_hint, nav_row

MAX_TIERS = 25


def tier_role_problem(guild: discord.Guild, role: Optional[discord.Role]) -> Optional[str]:
    """Why Dexel can't hand out this role as a milestone reward (None when it can)."""
    if role is None:
        return "Dexel can't find that role."
    if role.is_default():
        return "@everyone can't be a milestone role."
    if role.managed:
        return f"{role.mention} is managed by an integration, so Dexel can't give it out."
    me = guild.me
    if me is None or role >= me.top_role:
        return (f"{role.mention} is above Dexel's highest role. Move Dexel's role higher in "
                "Server Settings > Roles, then try again.")
    return None


async def sync_tier_roles(bot: Any, guild: discord.Guild) -> None:
    """Give a new milestone role to members who already qualify (runs in the background)."""
    db = _get_db(bot)
    cog = bot.get_cog("invites")
    tracker = getattr(cog, "tracker", None) if cog else None
    if db is None or tracker is None:
        return
    try:
        tiers = await db.get_invite_roles(guild.id)
        for uid in await db.get_all_guild_recruiters(guild.id):
            asyncio.create_task(tracker.evaluate_invite_roles(guild, uid, db, precomputed_roles_tiers=tiers))
    except Exception:
        pass


class TierModal(ModernModal, title="Milestone role"):
    threshold = discord.ui.TextInput(label="Net invites needed", placeholder="e.g. 5", max_length=5)

    def __init__(self, panel: "InvitesSetupPanel", role: discord.Role):
        super().__init__()
        self.panel = panel
        self.role = role
        current = next((t["threshold"] for t in panel.tiers if t["role_id"] == role.id), None)
        if current is not None:
            self.threshold.default = str(current)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            value = int(self.threshold.value.strip())
            if value <= 0:
                raise ValueError
        except ValueError:
            await send_result(interaction, "Net invites needed must be a whole number above 0.", ok=False)
            return
        p = self.panel
        await p.db.add_invite_role(p.guild.id, self.role.id, value)
        await sync_tier_roles(p.bot, p.guild)
        await p.done(interaction, f"Members get {self.role.mention} at {value:,} net invites. "
                                  "Members who already qualify get it now.")


class InvitesSetupPanel(SetupPanel):
    module = "invites"
    title = "Invites"
    about = (
        "When someone joins, Dexel checks which invite they used and credits the member who made it.",
        "Accounts younger than the fake account age count as fake. Rejoins can count as fake too.",
        "Net invites are joins minus leaves and fakes. Milestone roles are given out automatically.",
        "`/invites view` shows a member's invites and server growth. `/invites leaderboard` shows top inviters.",
    )

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any],
                 tiers: Optional[List[Dict[str, Any]]] = None):
        self.tiers: List[Dict[str, Any]] = list(tiers or [])
        super().__init__(bot, author_id, guild, cfg)

    # --- loading ---
    @staticmethod
    async def _load(bot: Any, guild: discord.Guild):
        db = _get_db(bot)
        cfg = await db.get_module_config("invites", guild.id)
        tiers = [dict(r) for r in await db.get_invite_roles(guild.id)]
        return cfg, tiers

    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any) -> "InvitesSetupPanel":
        cfg, tiers = await cls._load(bot, interaction.guild)
        panel = cls(bot, interaction.user.id, interaction.guild, cfg, tiers)
        await interaction.response.send_message(view=panel)
        try:
            panel.message = await interaction.original_response()
        except discord.HTTPException:
            pass
        return panel

    async def reload(self) -> None:
        self.cfg, self.tiers = await self._load(self.bot, self.guild)

    # --- text ---
    def _rules_text(self) -> str:
        days = int(self.cfg.get("fake_threshold_days") or 0)
        fake = f"accounts under {days} day{'s' if days != 1 else ''} count as fake" if days else "no account age check"
        return fake + (", rejoins count as fake" if self.cfg.get("dont_count_rejoins") else "")

    def status(self) -> str:
        if not can_read_invites(self.guild):
            return "**Dexel can't see invites.** Give it Manage Server, then turn tracking on."
        if self.cfg.get("enabled"):
            return f"**Invite tracking is on.** Every join is credited to its inviter ({self._rules_text()})."
        return "**Invite tracking is off.** Turn it on to start counting who invited whom."

    def describe_change(self, key: str) -> str:
        if key == "fake_threshold_days":
            days = int(self.cfg.get(key) or 0)
            return f"Accounts under {days} day{'s' if days != 1 else ''} now count as fake." if days else \
                "Account age check is off. New accounts count as regular joins."
        if key == "dont_count_rejoins":
            return "Rejoins now count as fake." if self.cfg.get(key) else "Rejoins now count as regular joins."
        return super().describe_change(key)

    def _tier_lines(self) -> List[str]:
        lines = []
        for t in self.tiers:
            role = self.guild.get_role(int(t["role_id"]))
            lines.append(f"**{int(t['threshold']):,}** net invites: {role.mention if role else 'deleted role'}")
        return lines

    # --- pages ---
    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        return [
            self.page_button("Settings", "settings", "settings"),
            self.gate_button(),
            self.page_button("Milestone roles", "trophy", "roles"),
            self.more_button(),
        ]

    def page_settings(self) -> List[Any]:
        n = len(self.tiers)
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Fake account age", f"{self.fmt('fake_threshold_days')} days" if self.cfg.get("fake_threshold_days")
                 else "Off", self.edit_button("fake_threshold_days")),
                ("Rejoins count as fake", self.fmt("dont_count_rejoins"), self.edit_button("dont_count_rejoins")),
                ("Milestone roles", f"{n} role{'s' if n != 1 else ''}" if n else "None yet",
                 self.page_button("Open", "trophy", "roles")),
            ]),
            discord.ui.Separator(visible=True),
            self.nav_row(),
        ]

    def page_roles(self) -> List[Any]:
        n = len(self.tiers)
        items: List[Any] = [self.header(
            f"**{n} milestone role{'s' if n != 1 else ''}.** Members get them when they reach the net invites."
            if n else "**No milestone roles yet.** Pick a role below to reward members who invite people.",
            page="Milestone roles",
        )]
        items.append(discord.ui.TextDisplay(tree(self._tier_lines())[:3500] if n
                                            else empty_hint("Pick a role, then enter the net invites it needs.")))
        items.append(discord.ui.Separator(visible=True))
        add = discord.ui.RoleSelect(placeholder="Add or change a milestone role", min_values=1, max_values=1)
        add.callback = self._on_pick_role
        items.append(nav_row(add))
        if n:
            options = []
            for t in self.tiers[:25]:
                role = self.guild.get_role(int(t["role_id"]))
                options.append(discord.SelectOption(
                    label=(role.name if role else f"Deleted role {t['role_id']}")[:100], value=str(t["role_id"]),
                    description=f"At {int(t['threshold']):,} net invites"[:100]))
            remove = discord.ui.Select(placeholder="Remove a milestone role", options=options)
            remove.callback = self._on_remove
            items.append(nav_row(remove))
        items.append(self.nav_row())
        return items

    def page_more(self) -> List[Any]:
        items = super().page_more()
        items.insert(2, discord.ui.TextDisplay("-# Milestone roles and invite counts are kept."))
        return items

    # --- callbacks ---
    async def _toggle_gate(self, interaction: discord.Interaction) -> None:
        if not self.cfg.get("enabled") and not can_read_invites(self.guild):
            await send_result(interaction, "Dexel needs Manage Server to see which invite each member used. "
                                           "Give it that permission, then turn tracking on.", ok=False)
            return
        await super()._toggle_gate(interaction)

    async def _on_pick_role(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values", [])
        role = self.guild.get_role(int(values[0])) if values else None
        problem = tier_role_problem(self.guild, role)
        if problem:
            await send_result(interaction, problem, ok=False)
            return
        if len(self.tiers) >= MAX_TIERS and not any(t["role_id"] == role.id for t in self.tiers):
            await send_result(interaction, f"You can have up to {MAX_TIERS} milestone roles. Remove one first.", ok=False)
            return
        await interaction.response.send_modal(TierModal(self, role))

    async def _on_remove(self, interaction: discord.Interaction) -> None:
        role_id = int((interaction.data or {}).get("values", ["0"])[0])
        role = self.guild.get_role(role_id)
        name = role.mention if role else "this deleted role"
        if not await confirm_in_place(interaction, f"Members stop earning {name} from invites. "
                                                   "Members who already have it keep it.",
                                      confirm_label="Remove", title="Remove this milestone role?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        await self.db.remove_invite_role(self.guild.id, role_id)
        await self.done(interaction, f"Removed the milestone role {name}.")


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
