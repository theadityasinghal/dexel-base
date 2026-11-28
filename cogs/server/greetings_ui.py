"""`/greetings` panel, built on utils.modules.panel.

Pages: home, Settings (what's on, channels, auto role), Welcome, Goodbye and Welcome DM (what each card says, its
picture, a Test button) and Placeholders (the tokens a message can use).
"""

from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from utils import theme as _theme
from utils.modules.panel import SetupPanel, nav_row, settings_grid
from utils.modules.specs.greetings import POST_PERMS
from utils.modules.stage import missing_channel_perms
from utils.theme import GREETINGS as THEME
from utils.ui import ModernModal, icon_button as _icon_button

SIDES = {
    "join": {"name": "Welcome", "noun": "welcome", "icon": "hand", "anim": "wave"},
    "leave": {"name": "Goodbye", "noun": "goodbye", "icon": "door", "anim": "door"},
    "dm": {"name": "Welcome DM", "noun": "welcome DM", "icon": "mail", "anim": "mug"},
}

PLACEHOLDERS = (
    ("Member", (
        "`{mention}` mentions the member",
        "`{username}` their username",
        "`{display_name}` their server name",
        "`{user_id}` their ID",
        "`{created_at}` when the account was made",
        "`{account_age}` account age in days",
        "`{joined_at}` the day they joined",
    )),
    ("Server", (
        "`{server}` server name",
        "`{server_id}` server ID",
        "`{server_icon}` a link to the server icon",
        "`{server_owner}` and `{server_owner_mention}` the owner",
        "`{rules_channel}` the rules channel",
        "`{member_count}` member count, `{member_count_ordinal}` as 22nd",
        "`{boost_count}` boosts, `{boost_tier}` boost level",
    )),
    ("Welcome and welcome DM", (
        "`{inviter}` and `{inviter_mention}` who invited them",
        "`{inviter_invites}` how many people the inviter brought",
    )),
    ("Goodbye", (
        "`{joined_duration}` how long they were in the server",
    )),
)

FRIENDLY = {
    "join_enabled": "Welcome messages",
    "leave_enabled": "Goodbye messages",
    "dm_enabled": "Welcome DM",
    "join_card_enabled": "Welcome picture",
    "leave_card_enabled": "Goodbye picture",
    "dm_card_enabled": "Welcome DM picture",
}


# --- themed helpers --------------------------------------------------------------------------------

def icon(name: str) -> Any:
    return _theme.icon(THEME, name)


def anim(word: str) -> Any:
    """The greetings icon for a word, inside text."""
    return _theme.emoji(THEME, word, animated=True)


def icon_button(label: str, icon_name: str, style: discord.ButtonStyle = discord.ButtonStyle.secondary,
                callback: Any = None, **kwargs: Any) -> discord.ui.Button:
    return _icon_button(label, icon_name, style, callback, theme=THEME, **kwargs)


def working_line(text: str) -> discord.ui.TextDisplay:
    return discord.ui.TextDisplay(f"{_theme.loading(THEME)} **{text}**")


def lock(view: discord.ui.LayoutView) -> discord.ui.LayoutView:
    for item in view.walk_children():
        if isinstance(item, (discord.ui.Button, discord.ui.Select)) and getattr(item, "url", None) is None:
            item.disabled = True
    return view


def _short(text: Optional[str], limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


# --- editors -----------------------------------------------------------------------------------------

class MessageModal(ModernModal):
    """Every word of one card: the message line, heading, text and small line."""

    def __init__(self, panel: "GreetingsSetupPanel", side: str):
        super().__init__(title=f"{SIDES[side]['name']} card")
        from cogs.server.greetings import DEFAULT_TEXT

        self.panel, self.side = panel, side
        cfg = panel.cfg
        self.text = discord.ui.TextInput(
            label="Message line", style=discord.TextStyle.paragraph, max_length=2000, required=False,
            default=(cfg.get(f"{side}_text") if cfg.get(f"{side}_text") is not None else DEFAULT_TEXT[side])[:2000],
            placeholder="Shown first. {mention} pings the member.",
        )
        self.title_input = discord.ui.TextInput(
            label="Heading", max_length=256, required=False, default=(cfg.get(f"{side}_title") or "")[:256],
            placeholder="Welcome to {server}!" if side != "leave" else "Goodbye from {server}",
        )
        self.body = discord.ui.TextInput(
            label="Text", style=discord.TextStyle.paragraph, max_length=3000, required=False,
            default=(cfg.get(f"{side}_description") or "")[:3000], placeholder="Read the rules in {rules_channel}.",
        )
        self.footer = discord.ui.TextInput(
            label="Small line", max_length=500, required=False, default=(cfg.get(f"{side}_footer") or "")[:500],
            placeholder="You are our {member_count_ordinal} member",
        )
        for item in (self.text, self.title_input, self.body, self.footer):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        s = self.side
        await self.panel.save(
            interaction, f"{SIDES[s]['name']} card saved.",
            **{
                f"{s}_text": self.text.value.strip(),
                f"{s}_title": self.title_input.value.strip(),
                f"{s}_description": self.body.value.strip(),
                f"{s}_footer": self.footer.value.strip(),
            },
        )


# --- the panel ---------------------------------------------------------------------------------------

class GreetingsSetupPanel(SetupPanel):
    module = "greetings"
    title = "Greetings"
    theme = THEME
    about = (
        "When someone joins, Dexel posts a welcome card with a picture of them in the welcome channel.",
        "When someone leaves, Dexel can post a goodbye card too.",
        "Dexel can also DM new members their own welcome card.",
        "Placeholders like `{mention}` and `{server}` fill in the words.",
        "An auto role can be given to every new member.",
    )

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any]):
        self.working: Optional[str] = None
        super().__init__(bot, author_id, guild, cfg)

    def header(self, status: str, page: Optional[str] = None) -> discord.ui.Item:
        title = f"{self.title} Setup" + (f": {page}" if page else "")
        word = {"Welcome": "wave", "Goodbye": "door", "Welcome DM": "mug"}.get(page or "", "wave")
        return discord.ui.TextDisplay(f"## {anim(word)} {title}\n{status}")

    def render(self) -> None:
        super().render()
        if self.working:
            container = self.children[0]
            container.add_item(working_line(self.working))
            lock(self)

    # --- text ---
    def _missing(self, cid: Any, picture: bool = True) -> list:
        if not cid:
            return []
        perms = POST_PERMS if picture else ("view_channel", "send_messages")
        return missing_channel_perms(self.guild, self.guild.get_channel(int(cid)), perms)

    def status(self) -> str:
        c = self.cfg
        join = c.get("join_channel_id") if c.get("join_enabled") else None
        leave = c.get("leave_channel_id") if c.get("leave_enabled") else None
        dm = bool(c.get("dm_enabled"))
        if not self.ready:
            return "**Greetings are not set up.** Use 1-click setup, or pick a welcome channel in Settings."
        for side, cid in (("join", join), ("leave", leave)):
            missing = self._missing(cid, bool(c.get(f"{side}_card_enabled", True)))
            if missing:
                return f"**Dexel can't post in <#{cid}>.** Missing: {', '.join(p.label for p in missing)}."
        parts = ([f"welcomes in <#{join}>"] if join else []) + ([f"goodbyes in <#{leave}>"] if leave else []) \
            + (["a welcome DM"] if dm else [])
        if not parts:
            return (f"**Greetings are {'on' if c.get('enabled') else 'off'}, but every message is off.** "
                    "Turn one on in Welcome, Goodbye or Welcome DM.")
        posts = ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]
        if c.get("enabled"):
            return f"**Greetings are on.** Dexel sends {posts}."
        return f"**Greetings are off.** Turn them on to send {posts}."

    def _side_status(self, side: str) -> str:
        c, s = self.cfg, SIDES[side]
        if not c.get(f"{side}_enabled"):
            return f"**{s['name']} is off.** Turn it on below."
        if side == "dm":
            where = "in each new member's DMs"
        else:
            cid = c.get(f"{side}_channel_id")
            if not cid:
                return f"**{s['name']} has no channel.** Pick one below."
            where = f"in <#{cid}>"
        if not c.get("enabled"):
            return f"**Greetings are off,** so nothing is sent {where} yet."
        return f"**{s['name']} is on.** Cards are sent {where}."

    # --- pages ---
    def page_home(self) -> List[Any]:
        return [
            self.header(self.status()),
            self.about_block(),
            discord.ui.Separator(visible=True),
            nav_row(
                self.page_button("Settings", "settings", "settings",
                                 discord.ButtonStyle.secondary if not self.ready else discord.ButtonStyle.primary),
                self.gate_button(),
                self.more_button(),
            ),
            nav_row(
                self.page_button("Welcome", "hand", "join"),
                self.page_button("Goodbye", "door", "leave"),
                self.page_button("Welcome DM", "mail", "dm"),
                icon_button("Preview mine", "eye", callback=self._preview),
            ),
            self.casual_row(),
        ]

    def page_settings(self) -> List[Any]:
        news = (discord.ChannelType.text, discord.ChannelType.news)
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Welcome messages", self.fmt("join_enabled"), self.edit_button("join_enabled")),
                ("Welcome channel", self.fmt("join_channel_id"), None),
                ("Goodbye messages", self.fmt("leave_enabled"), self.edit_button("leave_enabled")),
                ("Goodbye channel", self.fmt("leave_channel_id"), None),
                ("Welcome DM", self.fmt("dm_enabled"), self.edit_button("dm_enabled")),
                ("Auto role", self.fmt("auto_role_id"), None),
            ], THEME),
            discord.ui.Separator(visible=True),
            self.channel_select("join_channel_id", "Welcome channel", news),
            self.channel_select("leave_channel_id", "Goodbye channel", news),
            self.role_select("auto_role_id", "Auto role (given to every new member)"),
            self.nav_row(),
        ]

    def _words(self, side: str) -> str:
        from cogs.server.greetings import DEFAULT_TEXT

        c = self.cfg
        text = c.get(f"{side}_text")
        line = _short(text, 90) if text else ("Nothing" if text == "" else f"Default: {DEFAULT_TEXT[side]}")
        extra = [x for x in (c.get(f"{side}_title"), c.get(f"{side}_description"), c.get(f"{side}_footer")) if x]
        return line + (f"\n-# Plus {len(extra)} more part{'s' if len(extra) != 1 else ''}: "
                       f"{_short(' / '.join(extra), 80)}" if extra else "")

    def _message_page(self, side: str) -> List[Any]:
        c, s = self.cfg, SIDES[side]
        rows = [
            (s["name"], self.fmt(f"{side}_enabled"), self.edit_button(f"{side}_enabled")),
            ("Words", self._words(side),
             icon_button("Edit", "edit", callback=lambda i, k=side: self._open_words(i, k))),
            ("Picture", ("On" if c.get(f"{side}_card_enabled", True) else "Off"),
             self.edit_button(f"{side}_card_enabled")),
        ]
        items: List[Any] = [self.header(self._side_status(side), page=s["name"]), *settings_grid(rows, THEME)]
        if side != "dm":
            items.append(self.channel_select(f"{side}_channel_id", f"{s['name']} channel",
                                             (discord.ChannelType.text, discord.ChannelType.news)))
        items += [
            discord.ui.Separator(visible=True),
            self.nav_row(
                icon_button(f"Test {s['noun']}", "test", callback=lambda i, k=side: self._test(i, k)),
                self.page_button("Placeholders", "info", "placeholders"),
            ),
        ]
        return items

    def page_join(self) -> List[Any]:
        return self._message_page("join")

    def page_leave(self) -> List[Any]:
        return self._message_page("leave")

    def page_dm(self) -> List[Any]:
        return self._message_page("dm")

    def page_placeholders(self) -> List[Any]:
        items: List[Any] = [self.header("**Use these in any part of a card.** "
                                        "Dexel fills them in when the card is sent.", page="Placeholders")]
        for heading, lines in PLACEHOLDERS:
            items.append(discord.ui.TextDisplay(f"**{heading}**\n" + "\n".join(lines)))
        items += [discord.ui.Separator(visible=True), self.nav_row()]
        return items

    # --- results ---
    def describe_change(self, key: str) -> str:
        value = self.cfg.get(key)
        if key in FRIENDLY:
            return f"{FRIENDLY[key]} {'on' if value else 'off'}."
        if key in ("join_channel_id", "leave_channel_id"):
            name = "Welcome" if key.startswith("join") else "Goodbye"
            return f"{name} channel set to <#{value}>." if value else f"{name} channel cleared."
        if key == "auto_role_id":
            return f"New members get <@&{value}>." if value else "Auto role cleared."
        return super().describe_change(key)

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        for key in ("join_channel_id", "leave_channel_id"):
            cid = values.get(key)
            missing = self._missing(cid, bool(self.cfg.get(f"{key.split('_')[0]}_card_enabled", True)))
            if missing:
                await self.send_result(
                    interaction,
                    f"Dexel can't post in <#{cid}> yet. Missing: {', '.join(p.label for p in missing)}.",
                    ok=False,
                )
        role_id = values.get("auto_role_id")
        role = self.guild.get_role(int(role_id)) if role_id and hasattr(self.guild, "get_role") else None
        me = getattr(self.guild, "me", None)
        if role is not None and me is not None:
            if role.managed or role >= me.top_role or not me.guild_permissions.manage_roles:
                await self.send_result(
                    interaction,
                    f"Dexel can't give {role.mention} yet. It needs Manage Roles and a role above it.",
                    ok=False,
                )

    # --- working state ---
    async def _show_working(self, interaction: discord.Interaction, text: str) -> None:
        self.working = text
        self.render()
        try:
            await self._edit(interaction)
        except discord.HTTPException:
            if not interaction.response.is_done():
                await interaction.response.defer()

    async def _stop_working(self, interaction: discord.Interaction, **kwargs: Any) -> None:
        self.working = None
        self.render()
        try:
            await interaction.edit_original_response(view=self, **kwargs)
        except discord.HTTPException:
            pass

    # --- actions ---
    async def _open_words(self, interaction: discord.Interaction, side: str) -> None:
        await interaction.response.send_modal(MessageModal(self, side))

    async def _preview(self, interaction: discord.Interaction) -> None:
        """Your own welcome, goodbye and welcome DM cards, privately, exactly as they would be sent."""
        from cogs.server.greetings import avatar_bytes, build_greeting_view, greeting_picture, \
            resolve_greeting_placeholders

        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if member is None:
            await self.send_result(interaction, "Run this in the server to preview it.", ok=False)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        avatar = await avatar_bytes(member)
        placeholders = resolve_greeting_placeholders(member, self.guild, inviter_user=member, inviter_invites=3)
        for side in ("join", "leave", "dm"):
            file = await greeting_picture(self.cfg, side, member, avatar)
            view = build_greeting_view(self.cfg, side, placeholders, file.filename if file else None, test=True)
            try:
                await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                                                **({"file": file} if file else {}))
            except discord.HTTPException:
                pass

    async def _test(self, interaction: discord.Interaction, side: str) -> None:
        from cogs.server.greetings import avatar_bytes, resolve_greeting_placeholders, send_greeting

        s = self.cfg
        name = SIDES[side]
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if member is None:
            await self.send_result(interaction, "Run this in the server to test it.", ok=False)
            return
        target: Any = member
        if side != "dm":
            cid = s.get(f"{side}_channel_id")
            target = self.guild.get_channel(int(cid)) if cid else None
            if target is None:
                await self.send_result(interaction, f"Pick a {name['noun']} channel first.", ok=False)
                return
            missing = self._missing(cid, bool(s.get(f"{side}_card_enabled", True)))
            if missing:
                await self.send_result(interaction, f"Dexel can't post in {target.mention}. Missing: "
                                                    f"{', '.join(p.label for p in missing)}.", ok=False)
                return
        await self._show_working(interaction, f"Sending a test {name['noun']}...")
        if side == "leave":
            placeholders = resolve_greeting_placeholders(member, self.guild)
        else:
            placeholders = resolve_greeting_placeholders(member, self.guild, inviter_user=member, inviter_invites=3)
        error = None
        try:
            await send_greeting(target, member, self.cfg, side, placeholders, await avatar_bytes(member), test=True)
        except discord.Forbidden:
            error = "Your DMs are closed, so Dexel couldn't send it." if side == "dm" else \
                "Discord refused the test message. Check Dexel's permissions in that channel."
        except discord.HTTPException as e:
            error = f"Discord refused the test message ({e.status})."
        await self._stop_working(interaction)
        if error:
            await self.send_result(interaction, error, ok=False)
        else:
            where = "your DMs" if side == "dm" else target.mention
            await self.send_result(interaction, f"Test {name['noun']} sent to {where}.")


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
