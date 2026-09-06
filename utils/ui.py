import asyncio
from typing import Dict, Tuple, List, Optional, Any, Callable
import logging
import discord
from discord import app_commands
from config import config

EMOJI_REPLY = "<:reply:1538269187502505984>"
EMOJI_REPLYCONT = "<:replycont:1538269142266806312>"
EMOJI_GIFT = "<a:Gift:1543937334876184708>"

# Brand Design Tokens
# User Preference: Pure White (0xFFFFFF) for all standard cards, Vibrant Pink (0xEB459E) for Premium
COLOR_DEFAULT = discord.Color(config.COLOR_DEFAULT)
COLOR_PREMIUM = discord.Color(config.COLOR_PREMIUM)

# Curated vibrant, flashy accent colors for giveaways
GIVEAWAY_COLORS: List[int] = [
    0x5865F2,  # Blurple
    0xEB459E,  # Hot Pink
    0x57F287,  # Emerald Green
    0xFEE75C,  # Golden Yellow
    0xED4245,  # Coral Red
    0xE67E22,  # Flame Orange
    0x9B59B6,  # Royal Purple
    0x1ABC9C,  # Cyber Teal
    0x3498DB,  # Sky Blue
    0xE91E63,  # Neon Rose
    0x00D2D3,  # Electric Cyan
    0xF368E0,  # Magenta Lilac
    0xF39C12,  # Warm Amber
    0x2ECC71,  # Vivid Mint
]


def get_random_giveaway_color(seed: Optional[int] = None) -> discord.Color:
    """Returns a vibrant, flashy accent color for giveaways (optionally seeded by giveaway ID)."""
    import random
    if seed is not None:
        val = random.Random(seed).choice(GIVEAWAY_COLORS)
    else:
        val = random.choice(GIVEAWAY_COLORS)
    return discord.Color(val)



def format_tree(title: Optional[str], items: List[str], bold_title: bool = True) -> str:
    """Format a list of strings into a minimal tree hierarchy using reply/replycont."""
    if not items:
        return f"**{title}**" if (title and bold_title) else (title or "")

    lines: List[str] = []
    if title:
        lines.append(f"**{title}**" if bold_title else title)

    for i, item in enumerate(items):
        prefix = EMOJI_REPLY if i == len(items) - 1 else EMOJI_REPLYCONT
        lines.append(f"{prefix} {item}")

    return "\n".join(lines)


def create_card(
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[List[Tuple[str, str, bool]]] = None,
    footer: Optional[str] = None,
    footer_icon: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    image_url: Optional[str] = None,
    color: Optional[discord.Color] = None,
    is_premium: bool = False,
    include_divider: bool = False,
) -> discord.Embed:
    """
    Standardized Dexel Card Embed Builder.
    Enforces clean typography, minimalist micro-copy, subtle horizontal dividers (---),
    and strict color discipline (Pure White for standard, Pink for Premium).
    """
    card_color = COLOR_PREMIUM if is_premium else (color or COLOR_DEFAULT)

    # Build description with modern hierarchy
    desc_parts = []
    if subtitle:
        desc_parts.append(subtitle)
    if include_divider and (subtitle or description):
        desc_parts.append("---")
    if description:
        desc_parts.append(description)

    final_description = "\n".join(desc_parts) if desc_parts else None

    embed = discord.Embed(
        title=title,
        description=final_description,
        color=card_color,
    )

    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    if image_url:
        embed.set_image(url=image_url)

    if fields:
        for name, value, inline in fields:
            embed.add_field(name=name, value=value, inline=inline)

    if footer:
        embed.set_footer(text=footer, icon_url=footer_icon)

    return embed


def sanitize_embeds_for_send(
    embeds: Optional[List[discord.Embed]],
    max_total_chars: int = 5500,
    max_embeds: int = 10,
) -> List[discord.Embed]:
    """
    Sanitizes a list of Discord Embed objects before sending, guaranteeing that:
    1. The number of embeds does not exceed max_embeds (Discord limit: 10).
    2. Each embed conforms to Discord field and string limits (<= 25 fields, title <= 256, desc <= 4096, field values <= 1024, etc.).
    3. Aggregate character length across all embeds strictly does not exceed max_total_chars (Discord limit: 6000).
    """
    if not embeds:
        return []

    valid_embeds: List[discord.Embed] = []
    current_total_chars = 0

    for emb in embeds[:max_embeds]:
        if not isinstance(emb, discord.Embed):
            continue

        # Clamp individual string properties
        if emb.title and len(emb.title) > 256:
            emb.title = emb.title[:253] + "..."
        if emb.description and len(emb.description) > 4000:
            emb.description = emb.description[:3950] + "\n• *(truncated)*"
        if emb.footer and emb.footer.text and len(emb.footer.text) > 2000:
            emb.set_footer(text=emb.footer.text[:1997] + "...", icon_url=emb.footer.icon_url)
        if emb.author and emb.author.name and len(emb.author.name) > 256:
            emb.set_author(name=emb.author.name[:253] + "...", url=emb.author.url, icon_url=emb.author.icon_url)

        # Truncate fields if > 25
        if len(emb.fields) > 25:
            trimmed_fields = emb.fields[:24]
            emb.clear_fields()
            for f in trimmed_fields:
                emb.add_field(name=f.name[:250], value=f.value[:1000], inline=f.inline)
            emb.add_field(name="Additional Fields", value="• *(additional fields truncated)*", inline=False)
        else:
            fields_copy = list(emb.fields)
            emb.clear_fields()
            for f in fields_copy:
                emb.add_field(name=f.name[:250], value=f.value[:1000], inline=f.inline)

        emb_len = len(emb)

        # Check aggregate character budget
        if current_total_chars + emb_len > max_total_chars:
            remaining_budget = max_total_chars - current_total_chars
            if remaining_budget > 300 and len(valid_embeds) == 0:
                # If this is the only embed and it's too large, trim fields / description so it fits
                if emb.fields:
                    emb.clear_fields()
                    emb.description = (emb.description or "")[:remaining_budget - 100] + "\n*(truncated)*"
                else:
                    emb.description = (emb.description or "")[:remaining_budget - 100] + "\n*(truncated)*"
                valid_embeds.append(emb)
            break

        valid_embeds.append(emb)
        current_total_chars += emb_len

    return valid_embeds


# =====================================================================
# DISCORD COMPONENTS V2 (LayoutView, Container, Section, Separator)
# =====================================================================

class ModernContainer(discord.ui.Container if hasattr(discord.ui, "Container") else object):
    """Native Components V2 Container with pure white/pink accent styling."""
    def __init__(self, *children, is_premium: bool = False, accent_color: Optional[discord.Color] = None, **kwargs):
        color = COLOR_PREMIUM if is_premium else (accent_color or COLOR_DEFAULT)
        if hasattr(discord.ui, "Container"):
            super().__init__(*children, accent_color=color, **kwargs)


def create_v2_card_container(
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[List[Any]] = None,
    footer: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    is_premium: bool = False,
    include_divider: bool = True,
    accent_color: Optional[discord.Color] = None,
) -> Optional[Any]:
    """
    Constructs a native Discord Components V2 Container item.
    Uses Container, Section, TextDisplay, Separator, and Thumbnail.
    """
    if not hasattr(discord.ui, "Container"):
        return None

    items = []

    # Title & Subtitle block
    header_lines = []
    if title:
        header_lines.append(f"### {title}")
    if subtitle:
        header_lines.append(f"*{subtitle}*")
    
    if header_lines:
        header_text = "\n".join(header_lines)
        if thumbnail_url and hasattr(discord.ui, "Section") and hasattr(discord.ui, "Thumbnail"):
            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(thumbnail_url),
                )
            )
        else:
            items.append(discord.ui.TextDisplay(header_text))

    if include_divider and hasattr(discord.ui, "Separator"):
        items.append(discord.ui.Separator(visible=True))

    if description:
        items.append(discord.ui.TextDisplay(description))

    if fields:
        for f in fields:
            if len(f) >= 2:
                f_name, f_val = f[0], f[1]
                field_content = f"**{f_name}**\n{f_val}"
                items.append(discord.ui.TextDisplay(field_content))

    if footer:
        if include_divider and hasattr(discord.ui, "Separator"):
            items.append(discord.ui.Separator(visible=False))
        items.append(discord.ui.TextDisplay(f"-# {footer}"))

    color = COLOR_PREMIUM if is_premium else (accent_color or COLOR_DEFAULT)
    return discord.ui.Container(*items, accent_color=color)


class ModernV2LayoutView(discord.ui.LayoutView if hasattr(discord.ui, "LayoutView") else discord.ui.View):
    """
    Components V2 Top-Level LayoutView for modern card interfaces.
    Gracefully wraps Container, Section, and ActionRow components.
    Includes centralized error handling, message reference tracking, and graceful timeout cleanup.
    """
    def __init__(self, timeout: Optional[float] = 180.0):
        super().__init__(timeout=timeout)
        self.message: Optional[discord.Message] = None

    def walk_components(self):
        """Recursively yields all components in this view (including nested children inside Containers and ActionRows)."""
        if hasattr(self, "walk_children"):
            yield from self.walk_children()
            return

        def _walk(items):
            for item in items:
                yield item
                if hasattr(item, "children") and isinstance(item.children, (list, tuple)):
                    yield from _walk(item.children)
                elif hasattr(item, "accessory") and item.accessory:
                    yield item.accessory

        yield from _walk(self.children)

    def disable_all_items(self, include_links: bool = False) -> None:
        """Safely disables all interactive components (buttons, selects, etc.)."""
        for item in self.walk_components():
            if hasattr(item, "disabled"):
                if not include_links and getattr(item, "style", None) == discord.ButtonStyle.link:
                    continue
                item.disabled = True

    async def on_timeout(self) -> None:
        """Safely disable all interactive buttons and selects upon view expiration."""
        try:
            self.disable_all_items()
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        """Centralized UI exception handling and telemetry dispatch."""
        logger = logging.getLogger("dexel.ui")
        logger.exception(f"Unhandled UI exception in {self.__class__.__name__} (item={item}): {error}", exc_info=error)

        client = getattr(interaction, "client", None)
        error_logger = getattr(client, "error_logger", None)
        if error_logger:
            try:
                await error_logger.log_error(error, interaction=interaction, context=f"UI View: {self.__class__.__name__}")
            except Exception:
                pass

        err_view = create_v2_card_view(
            title="Interaction Error",
            description="An unexpected error occurred while processing this action. Please try again.",
            accent_color=COLOR_DEFAULT,
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


def create_v2_card_view(
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[List[Any]] = None,
    footer: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    is_premium: bool = False,
    include_divider: bool = True,
    accent_color: Optional[discord.Color] = None,
    items: Optional[List[Any]] = None,
    timeout: Optional[float] = 180.0,
) -> discord.ui.LayoutView:
    """
    Creates a complete Components V2 LayoutView containing a stylized card container.
    """
    view = ModernV2LayoutView(timeout=timeout)
    container = create_v2_card_container(
        title=title,
        subtitle=subtitle,
        description=description,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        is_premium=is_premium,
        include_divider=include_divider,
        accent_color=accent_color,
    )
    if container:
        if items:
            for item in items:
                container.add_item(item)
        view.add_item(container)
    return view


create_card_view = create_v2_card_view


class Secrecy:
    """Helper to check owner and main guild IDs."""

    def __init__(self):
        self.owner_id = config.OWNER_ID
        self.main_guild_id = config.MAIN_GUILD_ID

    def usercheck(self, member: discord.User | discord.Member) -> bool:
        return member.id == self.owner_id

    def guildcheck(self, guild: discord.Guild) -> bool:
        return guild.id == self.main_guild_id


class MenuSelect(discord.ui.Select):
    """Generic select menu for displaying paginated/categorized views."""

    def __init__(self, pages: Dict[str, Tuple[str, str]], placeholder: str = "Choose an option..."):
        self.pages = pages
        options = [discord.SelectOption(label=label, value=key) for key, (label, _) in pages.items()]
        super().__init__(placeholder=placeholder, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        label, desc = self.pages[self.values[0]]
        view = create_v2_card_view(title=label, description=desc, accent_color=COLOR_DEFAULT)
        # Re-attach select menu to new view
        row = discord.ui.ActionRow()
        row.add_item(MenuSelect(self.pages, placeholder=self.placeholder))
        view.children[0].add_item(row)
        await interaction.response.edit_message(view=view)


class MenuView(ModernV2LayoutView):
    """Components V2 LayoutView container for MenuSelect restricted to the command author."""

    def __init__(self, pages: Dict[str, Tuple[str, str]], author_id: int, timeout: float = 120.0):
        super().__init__(timeout=timeout)
        self.pages = pages
        self.author_id = author_id
        self._build_layout()

    def _build_layout(self, current_key: Optional[str] = None) -> None:
        self.clear_items()
        first_key = current_key or list(self.pages.keys())[0]
        label, desc = self.pages[first_key]
        container = create_v2_card_container(title=label, description=desc, accent_color=COLOR_DEFAULT)
        row = discord.ui.ActionRow()
        row.add_item(MenuSelect(self.pages))
        container.add_item(row)
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This menu is not for you.", ephemeral=True)
            return False
        return True


class ServerInstallationPromptView(ModernV2LayoutView):
    """Components V2 Interactive view providing direct link buttons to add Dexel and join support."""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### 🚀 Add Dexel to Your Server\n*Choose an option below to get started:*"))
        row = discord.ui.ActionRow()
        if config.INVITE_URL:
            row.add_item(discord.ui.Button(label="Add to Server", style=discord.ButtonStyle.link, url=config.INVITE_URL))
        if config.GUILD_INVITE_LINK:
            row.add_item(discord.ui.Button(label="Support Server", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))
        if len(row.children) > 0:
            container.add_item(row)
        self.add_item(container)



class QuickStartGuideView(ModernV2LayoutView):
    """Components V2 Ephemeral quick-start guide providing immediate 1-click feature exploration."""

    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=180)
        self.author_id = author_id
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### 🚀 Dexel Quick-Start Navigation\n*Click a category below to explore guides and controls:*"))
        container.add_item(discord.ui.Separator(visible=True))

        row1 = discord.ui.ActionRow()
        btn_ai = discord.ui.Button(label="AI Studio", style=discord.ButtonStyle.secondary, emoji="🧠", custom_id="guide_ai")
        btn_ai.callback = self.ai_setup
        row1.add_item(btn_ai)

        btn_mod = discord.ui.Button(label="AutoLog & Mod", style=discord.ButtonStyle.secondary, emoji="🛡️", custom_id="guide_mod")
        btn_mod.callback = self.mod_setup
        row1.add_item(btn_mod)

        row2 = discord.ui.ActionRow()
        btn_ticket = discord.ui.Button(label="Tickets & FAQ", style=discord.ButtonStyle.secondary, emoji="🎫", custom_id="guide_ticket")
        btn_ticket.callback = self.ticket_setup
        row2.add_item(btn_ticket)

        btn_prof = discord.ui.Button(label="Profile & Gamification", style=discord.ButtonStyle.secondary, emoji="📊", custom_id="guide_prof")
        btn_prof.callback = self.profile_setup
        row2.add_item(btn_prof)

        container.add_item(row1)
        container.add_item(row2)
        self.add_item(container)

    async def ai_setup(self, interaction: discord.Interaction) -> None:
        view = create_v2_card_view(
            title="🧠 AI Assistant & Control Center",
            subtitle="Configure dedicated AI channels, BYOK provider slots, and server settings.",
            description=(
                f"{EMOJI_REPLYCONT} `/ai config` — Interactive dashboard to set up an AI channel\n"
                f"{EMOJI_REPLYCONT} `/ai chat <prompt>` — Direct intelligent tool chat\n"
                f"{EMOJI_REPLY} `/summarize` — Catch up on missed conversations with structured takeaways"
            ),
            include_divider=True,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    async def mod_setup(self, interaction: discord.Interaction) -> None:
        view = create_v2_card_view(
            title="🛡️ Auto-Logging & Moderation",
            subtitle="Keep your community safe with automated audit trails and swift moderation.",
            description=(
                f"{EMOJI_REPLYCONT} `/autolog config` — Configure logging for joins, edits, deletes & mod actions\n"
                f"{EMOJI_REPLYCONT} `/ban`, `/kick`, `/timeout`, `/warn` — Modern member moderation\n"
                f"{EMOJI_REPLY} `/slowmode` — Channel rate control with automatic expiry"
            ),
            include_divider=True,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    async def ticket_setup(self, interaction: discord.Interaction) -> None:
        view = create_v2_card_view(
            title="🎫 Ticketing & Knowledge Base",
            subtitle="Interactive ticket panels powered by AI-generated resolution summaries.",
            description=(
                f"{EMOJI_REPLYCONT} `/ticket config` — Deploy interactive button panels for tickets\n"
                f"{EMOJI_REPLY} `/ticket close` — Closes ticket with an AI-generated archive summary"
            ),
            include_divider=True,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    async def profile_setup(self, interaction: discord.Interaction) -> None:
        view = create_v2_card_view(
            title="📊 Activity & Profiles",
            subtitle="Gamify engagement with interactive profile cards and activity multipliers.",
            description=(
                f"{EMOJI_REPLYCONT} `/profile` — Multi-tab interactive user profile card\n"
                f"{EMOJI_REPLYCONT} `/activity leaderboard` — Server-wide engagement ranking\n"
                f"{EMOJI_REPLY} `/activity config` — Set XP point multipliers per channel"
            ),
            include_divider=True,
        )
        await interaction.response.send_message(view=view, ephemeral=True)


class ModernWelcomeView(ModernV2LayoutView):
    """
    Modern Components V2 Onboarding Action Bar attached to Dexel's welcome message.
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### 🚀 Welcome to Dexel\n*Select an option below to get started or view documentation:*"))
        
        row = discord.ui.ActionRow()
        btn_start = discord.ui.Button(
            label="Click here to get started",
            style=discord.ButtonStyle.primary,
            emoji="🚀",
            custom_id="dexel_welcome_get_started",
        )
        btn_start.callback = self.get_started
        row.add_item(btn_start)

        if hasattr(config, "DOCS_URL") and config.DOCS_URL:
            row.add_item(discord.ui.Button(label="Documentation", style=discord.ButtonStyle.link, url=config.DOCS_URL))
        if config.GUILD_INVITE_LINK:
            row.add_item(discord.ui.Button(label="Support Server", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))

        container.add_item(row)
        self.add_item(container)

    async def get_started(self, interaction: discord.Interaction) -> None:
        guide_view = QuickStartGuideView(author_id=interaction.user.id)
        await interaction.response.send_message(view=guide_view, ephemeral=True)


class PaginatorView(ModernV2LayoutView):
    """Modern Components V2 interactive paginator with navigation controls."""

    def __init__(
        self,
        pages: List[Any],
        author_id: int,
        timeout: float = 120.0,
        title: Optional[str] = None,
        footer_prefix: str = "Page",
    ) -> None:
        super().__init__(timeout=timeout)
        self.pages = pages
        self.author_id = author_id
        self.current_page = 0
        self.title = title
        self.footer_prefix = footer_prefix
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        page_data = self.pages[self.current_page] if self.pages else ""
        if isinstance(page_data, str):
            if self.title:
                container.add_item(discord.ui.TextDisplay(f"### {self.title}"))
                container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay(page_data))
        elif isinstance(page_data, dict):
            p_title = page_data.get("title", self.title)
            if p_title:
                container.add_item(discord.ui.TextDisplay(f"### {p_title}"))
                container.add_item(discord.ui.Separator(visible=True))
            if page_data.get("description"):
                container.add_item(discord.ui.TextDisplay(page_data["description"]))
            if page_data.get("fields"):
                for f_name, f_val in page_data["fields"]:
                    container.add_item(discord.ui.TextDisplay(f"**{f_name}**\n{f_val}"))
        elif isinstance(page_data, discord.Embed):
            if page_data.title:
                container.add_item(discord.ui.TextDisplay(f"### {page_data.title}"))
                container.add_item(discord.ui.Separator(visible=True))
            if page_data.description:
                container.add_item(discord.ui.TextDisplay(page_data.description))
            if page_data.fields:
                for f in page_data.fields:
                    container.add_item(discord.ui.TextDisplay(f"**{f.name}**\n{f.value}"))

        container.add_item(discord.ui.Separator(visible=True))
        
        # Navigation row inside container
        nav_row = discord.ui.ActionRow()
        prev_btn = discord.ui.Button(
            label="◀",
            style=discord.ButtonStyle.secondary,
            disabled=(self.current_page == 0),
            custom_id="paginator_prev",
        )
        prev_btn.callback = self._on_prev
        nav_row.add_item(prev_btn)

        page_count_btn = discord.ui.Button(
            label=f"{self.current_page + 1} / {max(len(self.pages), 1)}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            custom_id="paginator_count",
        )
        nav_row.add_item(page_count_btn)

        next_btn = discord.ui.Button(
            label="▶",
            style=discord.ButtonStyle.secondary,
            disabled=(self.current_page >= len(self.pages) - 1),
            custom_id="paginator_next",
        )
        next_btn.callback = self._on_next
        nav_row.add_item(next_btn)

        container.add_item(nav_row)
        self.add_item(container)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if self.current_page > 0:
            self.current_page -= 1
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if self.current_page < len(self.pages) - 1:
            self.current_page += 1
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This interactive menu is not for you.", ephemeral=True)
            return False
        return True


class ConfirmationView(ModernV2LayoutView):
    """Components V2 Standard confirmation / cancellation view."""

    def __init__(
        self,
        author_id: int,
        prompt_text: str = "Are you sure you want to proceed?",
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.prompt_text = prompt_text
        self.value: Optional[bool] = None
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(f"### ⚠️ Confirmation Required\n{self.prompt_text}"))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.danger, custom_id="confirm_action")
        confirm_btn.callback = self._on_confirm
        row.add_item(confirm_btn)

        cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id="cancel_action")
        cancel_btn.callback = self._on_cancel
        row.add_item(cancel_btn)

        container.add_item(row)
        self.add_item(container)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        self.value = True
        self.stop()
        await interaction.response.defer()

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.value = False
        self.stop()
        await interaction.response.defer()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot confirm or cancel this action.", ephemeral=True)
            return False
        return True


