"""`/ticket setup` panel on the setup toolkit (utils/modules/panel.py).

Settings come from the `tickets` ModuleSpec. Topics (up to 10, heading + optional subheading) are a spec field and
re-render the posted panel when they change. FAQs and the server rules live in their own tables (AI's panel edits
the same ones) and are edited here directly.
"""

from typing import Any, Dict, List, Optional

import io

import discord
from discord.ext import commands

from utils import theme as T
from utils.modules import FieldError
from utils.modules.panel import SetupPanel, _get_db, settings_grid, tree
from utils.modules.spec import validate_topics
from utils.modules.specs.tickets import POST_PERMS, THREAD_PERMS
from utils.modules.stage import missing_channel_perms
from utils.ui import ModernModal, confirm_in_place, empty_hint, icon_button, nav_row

MAX_FAQS = 25
MAX_TOPICS = 25
THEME = T.TICKETS
PANEL_KEYS = {"embed_title", "embed_description", "topics"}


async def send_result(interaction: discord.Interaction, text: str, ok: bool = True) -> None:
    await T.send_result(interaction, text, ok, THEME)


def _duration(seconds: Any) -> str:
    from cogs.tickets.tickets import format_duration_display

    return format_duration_display(int(seconds or 0)) if seconds else "Off"


# ==========================================
# MODALS
# ==========================================

class AutoCloseModal(ModernModal, title="Auto-close"):
    value = discord.ui.TextInput(label="Close idle tickets after", placeholder="e.g. 30m, 12h, 1d, 7d. 0 turns it off",
                                 max_length=20)

    def __init__(self, panel: "TicketsSetupPanel"):
        super().__init__()
        self.panel = panel
        current = panel.cfg.get("auto_close_seconds")
        self.value.default = _duration(current) if current else "0"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from cogs.tickets.tickets import parse_duration

        secs = parse_duration(self.value.value)
        if secs is None or not 0 <= secs <= 604800:
            await send_result(interaction, "Use a time up to 7d, like 30m, 12h or 1d. Use 0 to turn auto-close off.", ok=False)
            return
        text = f"Idle tickets close after {_duration(secs)}." if secs else "Auto-close is off."
        await self.panel.save(interaction, text, auto_close_seconds=secs)


class PanelTextModal(ModernModal, title="Panel text"):
    panel_title = discord.ui.TextInput(label="Title", max_length=256)
    panel_text = discord.ui.TextInput(label="Text", style=discord.TextStyle.paragraph, max_length=2000,
                                      placeholder="Shown on the panel and at the top of each ticket")

    def __init__(self, panel: "TicketsSetupPanel"):
        super().__init__()
        self.panel = panel
        self.panel_title.default = panel.cfg.get("embed_title") or ""
        self.panel_text.default = panel.cfg.get("embed_description") or ""

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from cogs.tickets.tickets import update_posted_panel

        p = self.panel
        try:
            await p.db.update_module_config("tickets", p.guild.id, embed_title=self.panel_title.value,
                                            embed_description=self.panel_text.value)
        except FieldError as e:
            await send_result(interaction, str(e), ok=False)
            return
        p.invalidate()
        await p.reload()
        updated = await update_posted_panel(p.bot, p.guild, p.cfg)
        await p.done(interaction, "Panel text saved." + (" The posted panel was updated too." if updated
                                                         else " Press Send panel to post it."))


class TopicModal(ModernModal, title="Topic"):
    heading = discord.ui.TextInput(label="Heading", max_length=100, placeholder="Billing")
    subheading = discord.ui.TextInput(label="Subheading (optional)", max_length=100, required=False,
                                      placeholder="Payments and refunds")

    def __init__(self, panel: "TicketsSetupPanel", index: Optional[int] = None):
        super().__init__(title="Edit topic" if index is not None else "Add a topic")
        self.panel = panel
        self.index = index
        if index is not None:
            current = panel.topics()[index]
            self.heading.default = current["heading"]
            self.subheading.default = current.get("subheading") or None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        topics = self.panel.topics()
        item = {"heading": self.heading.value, "subheading": self.subheading.value}
        if self.index is None:
            topics.append(item)
        elif 0 <= self.index < len(topics):
            topics[self.index] = item
        else:
            await send_result(interaction, "That topic was changed somewhere else. Open Topics again.", ok=False)
            return
        try:
            topics = validate_topics(topics, MAX_TOPICS)
        except FieldError as e:
            await send_result(interaction, str(e), ok=False)
            return
        heading = topics[self.index if self.index is not None else -1]["heading"]
        text = f"Topic {heading} saved." if self.index is not None else f"Topic {heading} added."
        await self.panel.save(interaction, text, topics=topics)


class AddFAQModal(ModernModal, title="Add an FAQ"):
    question = discord.ui.TextInput(label="Question", placeholder="How do I get verified?", max_length=200)
    answer = discord.ui.TextInput(label="Answer", style=discord.TextStyle.paragraph,
                                  placeholder="Go to #verify and press Verify.", max_length=1500)

    def __init__(self, panel: "TicketsSetupPanel"):
        super().__init__()
        self.panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = self.panel.bot.get_cog("ticket")
        if cog is None:
            await send_result(interaction, "Tickets isn't loaded right now. Try again in a moment.", ok=False)
            return
        await interaction.response.defer()  # the search embedding can take a moment
        ok, msg = await cog.add_faq(self.panel.guild.id, self.question.value, self.answer.value,
                                    created_by=interaction.user.id)
        if not ok:
            await send_result(interaction, msg, ok=False)
            return
        await self.panel.done(interaction, "FAQ added. Tickets and AI both use it.")


class RulesModal(ModernModal, title="Server rules"):
    rules = discord.ui.TextInput(label="Rules", style=discord.TextStyle.paragraph, max_length=4000, required=False,
                                 placeholder="1. Be respectful\n2. No spam")

    def __init__(self, panel: "TicketsSetupPanel"):
        super().__init__()
        self.panel = panel
        self.rules.default = (panel.rules_text or "")[:4000] or None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.rules.value.strip()
        await self.panel.db.set_server_rules(self.panel.guild.id, text, interaction.user.id)
        await self.panel.done(interaction, "Server rules saved. Tickets and AI both use them." if text
                              else "Server rules cleared.")


# ==========================================
# PANEL
# ==========================================

class TicketsSetupPanel(SetupPanel):
    module = "tickets"
    title = "Tickets"
    theme = THEME
    about = (
        "Members pick a topic (or press Open a ticket) on the panel and say what they need.",
        "Each ticket is a numbered private thread that only the member and staff can see.",
        "The AI answers first from your rules and FAQs. Call staff or Claim hands it to a person.",
        "Closing posts a summary and a transcript to the log channel and the member's DMs.",
    )

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any],
                 faqs: Optional[List[Dict[str, Any]]] = None, rules: str = "", image: Optional[str] = None):
        # Extras must exist before SetupPanel.__init__ renders the first page.
        self.faqs: List[Dict[str, Any]] = list(faqs or [])
        self.rules_text: str = rules or ""
        self.image = image
        self.topic_index: Optional[int] = None
        super().__init__(bot, author_id, guild, cfg)

    # --- loading ---
    @staticmethod
    async def _load(bot: Any, guild: discord.Guild):
        db = _get_db(bot)
        cfg = await db.get_module_config("tickets", guild.id)
        faqs = [dict(r) for r in await db.get_ticket_faqs(guild.id)]
        rules = await db.get_server_rules(guild.id) or ""
        return cfg, faqs, rules

    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any) -> "TicketsSetupPanel":
        # Answer first ("Dexel is thinking..."): the lists and the picture can take a moment.
        if not interaction.response.is_done():
            await interaction.response.defer(thinking=True)
        cfg, faqs, rules = await cls._load(bot, interaction.guild)
        file = None
        panel = cls(bot, interaction.user.id, interaction.guild, cfg, faqs, rules, file.filename if file else None)
        panel.message = await interaction.followup.send(view=panel, wait=True,
                                                        allowed_mentions=discord.AllowedMentions.none(),
                                                        **({"file": file} if file else {}))
        return panel

    def banner(self) -> Optional[discord.ui.Item]:
        if not self.image:
            return None
        return discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{self.image}"))

    def header(self, status: str, page: Optional[str] = None) -> discord.ui.Item:
        title = f"{self.title} Setup" + (f": {page}" if page else "")
        return discord.ui.TextDisplay(f"## {T.emoji(THEME, 'ticket', True)} {title}\n{status}")

    def render(self) -> None:
        super().render()
        for item in self.children:
            if isinstance(item, discord.ui.Container):
                item.accent_color = THEME.accent

    def topics(self) -> List[Dict[str, str]]:
        return [dict(t) for t in (self.cfg.get("topics") or [])]

    async def reload(self) -> None:
        self.cfg, self.faqs, self.rules_text = await self._load(self.bot, self.guild)

    # --- helpers ---
    def _channel(self, key: str) -> Optional[discord.TextChannel]:
        cid = self.cfg.get(key)
        ch = self.guild.get_channel(int(cid)) if cid else None
        return ch if isinstance(ch, discord.TextChannel) else None

    def _panel_target(self) -> Optional[discord.TextChannel]:
        return self._channel("panel_channel_id") or self._channel("ticket_channel_id")

    def _panel_posted(self) -> bool:
        return bool(self.cfg.get("panel_channel_id") and self.cfg.get("panel_message_id"))

    # --- text ---
    def status(self) -> str:
        c = self.cfg
        ch = c.get("ticket_channel_id")
        if not ch:
            return "**Tickets are not set up.** Use 1-click setup, or pick a ticket channel and staff role in Settings."
        if not c.get("staff_role_id"):
            return "**Tickets need a staff role.** Pick one in Settings so staff can see tickets."
        missing = missing_channel_perms(self.guild, self.guild.get_channel(int(ch)), THREAD_PERMS)
        if missing:
            return (f"**Dexel can't open tickets in <#{ch}>.** Missing: {', '.join(p.label for p in missing)}. "
                    "1-click setup can fix this.")
        if not c.get("enabled"):
            return "**Tickets are off.** Turn them on so members can open tickets."
        if not self._panel_posted():
            return "**Tickets are on, but the panel isn't posted.** Press Send panel so members can open tickets."
        return f"**Tickets are on.** Members open tickets from the panel in <#{c['panel_channel_id']}>."

    def ping_warning(self) -> Optional[str]:
        from cogs.tickets.tickets import can_ping_role

        rid = self.cfg.get("staff_role_id")
        role = self.guild.get_role(int(rid)) if rid else None
        if role is None:
            return None
        channel = self._channel("ticket_channel_id")
        if can_ping_role(self.guild, channel, role):
            return None
        return (f"{role.mention} can't be pinged by Dexel. Staff are still added to each ticket thread, so they "
                "get notified. To ping the role too, make it mentionable or give Dexel Mention All Roles.")

    def home_extra(self) -> List[Any]:
        warning = self.ping_warning()
        return [discord.ui.TextDisplay(f"-# {T.emoji(THEME, 'alert')} {warning}")] if warning else []

    def describe_change(self, key: str) -> str:
        labels = {
            "ticket_channel_id": ("Ticket channel set to {}.", "Ticket channel cleared."),
            "staff_role_id": ("Staff role set to {}.", "Staff role cleared."),
            "log_channel_id": ("Ticket logs go to {}.", "Log channel cleared. Ticket summaries only go to the member."),
            "panel_channel_id": ("Send panel now posts in {}.", "Send panel now posts in the ticket channel."),
        }
        if key in labels:
            set_text, cleared = labels[key]
            return set_text.format(self.fmt(key)) if self.cfg.get(key) else cleared
        if key == "ai_enabled":
            return "AI replies are on." if self.cfg.get(key) else "AI replies are off. New tickets ping staff right away."
        if key == "ai_system_prompt":
            return "AI instructions saved." if self.cfg.get(key) else "AI instructions cleared."
        return super().describe_change(key)

    async def after_save(self, interaction: discord.Interaction, values: Dict[str, Any]) -> None:
        if PANEL_KEYS & set(values):
            from cogs.tickets.tickets import update_posted_panel

            await update_posted_panel(self.bot, self.guild, self.cfg)
        problems = []
        for key, perms in (("ticket_channel_id", THREAD_PERMS), ("log_channel_id", POST_PERMS),
                           ("panel_channel_id", POST_PERMS)):
            if values.get(key):
                missing = missing_channel_perms(self.guild, self.guild.get_channel(int(values[key])), perms)
                if missing:
                    problems.append(f"Dexel can't use <#{values[key]}> yet. Missing: "
                                    f"{', '.join(p.label for p in missing)}.")
        if problems:
            await send_result(interaction, " ".join(problems) + " 1-click setup can fix this.", ok=False)

    # --- pages ---
    def home_buttons(self) -> List[Optional[discord.ui.Item]]:
        return [
            self.page_button("Settings", "settings", "settings",
                             discord.ButtonStyle.primary if self.ready else discord.ButtonStyle.secondary),
            self.gate_button(),
            icon_button("Send panel", "send", callback=self._send_panel, disabled=not self.ready),
            self.page_button("Topics", "list", "topics"),
            self.more_button(),
        ]

    def page_settings(self) -> List[Any]:
        prompt = (self.cfg.get("ai_system_prompt") or "").strip()
        title = self.cfg.get("embed_title") or "Support"
        rules = self.rules_text.strip()
        return [
            self.header(self.status(), page="Settings"),
            *settings_grid([
                ("Ticket channel", self.fmt("ticket_channel_id"), None),
                ("Staff role", self.fmt("staff_role_id"), None),
                ("Log channel", self.fmt("log_channel_id"), None),
                ("Open tickets per member", self.fmt("max_open"), self.edit_button("max_open")),
                ("Auto-close idle tickets", _duration(self.cfg.get("auto_close_seconds")),
                 icon_button("Edit", "clock", callback=self._edit_auto_close)),
                ("AI replies first", self.fmt("ai_enabled"), self.edit_button("ai_enabled")),
                ("AI instructions", f"{len(prompt)} characters" if prompt else "Not set",
                 self.edit_button("ai_system_prompt")),
                ("Panel text", title[:100], icon_button("Edit", "edit", callback=self._edit_panel_text)),
                ("FAQs", f"{len(self.faqs)} of {MAX_FAQS}" if self.faqs else "None yet",
                 self.page_button("Open", "help", "faqs")),
                ("Server rules", f"{len(rules)} characters" if rules else "Not set",
                 self.page_button("Open", "rules", "rules")),
            ]),
            discord.ui.Separator(visible=True),
            self.channel_select("ticket_channel_id", "Ticket channel (tickets open as private threads here)"),
            self.role_select("staff_role_id", "Staff role (sees every ticket)"),
            self.channel_select("log_channel_id", "Log channel (ticket summaries)"),
            self.channel_select("panel_channel_id", "Panel channel (default: the ticket channel)"),
            self.nav_row(),
        ]

    def page_topics(self) -> List[Any]:
        topics = self.topics()
        n = len(topics)
        items: List[Any] = [self.header(
            f"**{n} of {MAX_TOPICS} topics.** Members pick one on the panel when they open a ticket." if n
            else "**No topics.** Members open tickets with one button. Add topics to let them pick what it's about.",
            page="Topics",
        )]
        if topics:
            lines = []
            for i, t in enumerate(topics):
                mark = " (picked)" if i == self.topic_index else ""
                line = f"**{i + 1}. {t['heading']}**{mark}"
                if t.get("subheading"):
                    line += f"\n{tree([t['subheading']], THEME)}"
                lines.append(line)
            items.append(discord.ui.TextDisplay("\n".join(lines)[:3500]))
            items.append(discord.ui.Separator(visible=True))
            select = discord.ui.Select(
                placeholder="Pick a topic to edit, move or remove",
                options=[discord.SelectOption(label=t["heading"][:100], value=str(i),
                                              description=(t.get("subheading") or "")[:100] or None,
                                              default=i == self.topic_index)
                         for i, t in enumerate(topics)],
            )
            select.callback = self._on_pick_topic
            items.append(nav_row(select))
            picked = self.topic_index is not None and 0 <= self.topic_index < n
            items.append(nav_row(
                icon_button("Edit", "edit", callback=self._edit_topic, disabled=not picked),
                icon_button("Up", "up", callback=self._topic_up, disabled=not picked or self.topic_index == 0),
                icon_button("Down", "down", callback=self._topic_down, disabled=not picked or self.topic_index == n - 1),
                icon_button("Remove", "trash", discord.ButtonStyle.danger, self._remove_topic, disabled=not picked),
            ))
        else:
            items.append(discord.ui.TextDisplay(empty_hint("Press Add topic. Example: Billing, Report a member, Other.")))
            items.append(discord.ui.Separator(visible=True))
        items.append(nav_row(icon_button("Add topic", "plus", discord.ButtonStyle.primary, self._add_topic,
                                         disabled=n >= MAX_TOPICS)))
        items.append(self.nav_row())
        return items

    def page_faqs(self) -> List[Any]:
        n = len(self.faqs)
        items: List[Any] = [self.header(
            f"**{n} of {MAX_FAQS} FAQs.** The ticket AI searches them to answer members." if n
            else "**No FAQs yet.** Add one so the ticket AI can answer common questions.",
            page="FAQs",
        )]
        if self.faqs:
            text = "\n".join(f"**{f['question']}**\n{tree([str(f['answer'])[:200]])}" for f in self.faqs)
            items.append(discord.ui.TextDisplay(text[:3500]))
        else:
            items.append(discord.ui.TextDisplay(empty_hint("Press Add FAQ to write the first one. AI's panel shares these.")))
        items.append(discord.ui.Separator(visible=True))
        if self.faqs:
            select = discord.ui.Select(
                placeholder="Delete an FAQ",
                options=[discord.SelectOption(label=str(f["question"])[:100], value=str(f["id"]),
                                              description=str(f["answer"])[:100]) for f in self.faqs[:25]],
            )
            select.callback = self._on_delete_faq
            items.append(nav_row(select))
        items.append(nav_row(icon_button("Add FAQ", "plus", discord.ButtonStyle.primary, self._on_add_faq,
                                         disabled=n >= MAX_FAQS)))
        items.append(self.nav_row())
        return items

    def page_rules(self) -> List[Any]:
        rules = self.rules_text.strip()
        items: List[Any] = [self.header(
            "**Server rules are set.** Tickets and AI use them to answer questions." if rules
            else "**No server rules yet.** Write them, or import them from your rules channel.",
            page="Server rules",
        )]
        if rules:
            items.append(discord.ui.TextDisplay(rules[:1500] + ("..." if len(rules) > 1500 else "")))
        items.append(discord.ui.Separator(visible=True))
        importer = discord.ui.ChannelSelect(
            placeholder="Import rules from a channel (reads its last 20 messages)",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1, max_values=1,
        )
        importer.callback = self._on_import_rules
        items.append(nav_row(importer))
        items.append(nav_row(
            icon_button("Edit", "edit", discord.ButtonStyle.primary, self._edit_rules),
            icon_button("Clear", "trash", discord.ButtonStyle.danger, self._clear_rules, disabled=not rules),
        ))
        items.append(self.nav_row())
        return items

    # --- topic callbacks ---
    async def _on_pick_topic(self, interaction: discord.Interaction) -> None:
        self.topic_index = int(((interaction.data or {}).get("values") or ["0"])[0])
        self.render()
        await self._edit(interaction)

    async def _add_topic(self, interaction: discord.Interaction) -> None:
        if len(self.topics()) >= MAX_TOPICS:
            await send_result(interaction, f"You have {MAX_TOPICS} topics, the most allowed. Remove one first.", ok=False)
            return
        self.topic_index = None
        await interaction.response.send_modal(TopicModal(self))

    async def _edit_topic(self, interaction: discord.Interaction) -> None:
        if self.topic_index is None or self.topic_index >= len(self.topics()):
            await send_result(interaction, "Pick a topic first.", ok=False)
            return
        await interaction.response.send_modal(TopicModal(self, self.topic_index))

    async def _move_topic(self, interaction: discord.Interaction, step: int) -> None:
        topics = self.topics()
        i = self.topic_index
        if i is None or not 0 <= i + step < len(topics):
            await interaction.response.defer()
            return
        topics[i], topics[i + step] = topics[i + step], topics[i]
        self.topic_index = i + step
        await self.save(interaction, f"Moved {topics[i + step]['heading']} to place {i + step + 1}.", topics=topics)

    async def _topic_up(self, interaction: discord.Interaction) -> None:
        await self._move_topic(interaction, -1)

    async def _topic_down(self, interaction: discord.Interaction) -> None:
        await self._move_topic(interaction, 1)

    async def _remove_topic(self, interaction: discord.Interaction) -> None:
        topics = self.topics()
        i = self.topic_index
        if i is None or i >= len(topics):
            await send_result(interaction, "Pick a topic first.", ok=False)
            return
        heading = topics[i]["heading"]
        if not await confirm_in_place(interaction, "Members can't pick it any more. Open tickets keep their topic.",
                                      confirm_label="Remove", title=f"Remove the topic {heading}?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        del topics[i]
        self.topic_index = None
        await self.save(interaction, f"Topic {heading} removed.", topics=topics)

    # --- callbacks ---
    async def _edit_auto_close(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AutoCloseModal(self))

    async def _edit_panel_text(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PanelTextModal(self))

    async def _edit_rules(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(RulesModal(self))

    async def _on_add_faq(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AddFAQModal(self))

    async def _send_panel(self, interaction: discord.Interaction) -> None:
        from cogs.tickets.tickets import post_ticket_panel

        await self.reload()
        if not self.ready:
            await send_result(interaction, "Pick a ticket channel and staff role first, or use 1-click setup.", ok=False)
            return
        ch = self._panel_target()
        if ch is None:
            await send_result(interaction, "The ticket channel is gone. Pick a new one in Settings.", ok=False)
            return
        missing = missing_channel_perms(self.guild, ch, POST_PERMS)
        if missing:
            await send_result(interaction, f"Dexel can't post in {ch.mention}. Missing: "
                                           f"{', '.join(p.label for p in missing)}.", ok=False)
            return
        await interaction.response.defer()
        try:
            await post_ticket_panel(self.bot, ch, self.cfg)
        except discord.HTTPException:
            await send_result(interaction, f"Discord didn't let Dexel post in {ch.mention}.", ok=False)
            return
        note = "" if self.cfg.get("enabled") else " Tickets are off, so turn them on before members use it."
        await self.done(interaction, f"Ticket panel posted in {ch.mention}.{note}")

    async def _on_delete_faq(self, interaction: discord.Interaction) -> None:
        faq_id = int((interaction.data or {}).get("values", ["0"])[0])
        if not await confirm_in_place(interaction, "This FAQ is removed for Tickets and AI.",
                                      confirm_label="Delete", title="Delete this FAQ?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        cog = self.bot.get_cog("ticket")
        if cog is not None:
            ok, msg = await cog.remove_faq(self.guild.id, faq_id)
        else:
            ok = await self.db.delete_ticket_faq(self.guild.id, faq_id)
            msg = "FAQ deleted." if ok else "No FAQ with that ID in this server."
        await self.done(interaction, msg, ok=ok)

    async def _clear_rules(self, interaction: discord.Interaction) -> None:
        if not await confirm_in_place(interaction, "Tickets and AI stop using your server rules.",
                                      confirm_label="Clear", title="Clear the server rules?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        await self.db.set_server_rules(self.guild.id, "", interaction.user.id)
        await self.done(interaction, "Server rules cleared.")

    async def _on_import_rules(self, interaction: discord.Interaction) -> None:
        from utils.rules_helper import fetch_and_parse_channel_rules

        values = (interaction.data or {}).get("values", [])
        ch = self.guild.get_channel(int(values[0])) if values else None
        if ch is None:
            await send_result(interaction, "Dexel can't see that channel.", ok=False)
            return
        await interaction.response.defer()
        try:
            rules, stats = await fetch_and_parse_channel_rules(ch, limit=20)
        except Exception as e:
            await send_result(interaction, f"Couldn't read rules from {ch.mention}: {e}", ok=False)
            return
        if not rules:
            await send_result(interaction, f"No rules found in the last 20 messages of {ch.mention}.", ok=False)
            return
        await self.db.set_server_rules(self.guild.id, rules, interaction.user.id)
        await self.done(interaction, f"Imported rules from {ch.mention} ({stats.get('messages_scanned', 0)} messages read).")


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
