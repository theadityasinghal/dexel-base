import discord
from discord import app_commands
from discord.ext import commands
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import (
    ModernV2LayoutView,
    format_card_header,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)
from utils.members import ensure_chunked


class ServerLayoutView(ModernV2LayoutView):
    """Read-only server info card. Dexel's settings for the server live in /dashboard."""

    def __init__(self, guild: discord.Guild) -> None:
        super().__init__(timeout=None)
        self.guild = guild
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        guild_name = str(self.guild.name).strip() if getattr(self.guild, "name", None) else ""
        safe_name = guild_name or f"Server ({self.guild.id})"
        header_text = format_card_header(safe_name)
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        created_ts = int(self.guild.created_at.timestamp())
        owner_str = f"<@{self.guild.owner_id}>" if self.guild.owner_id else "Unknown"
        total_members = self.guild.member_count or len(self.guild.members)  # cache-ok: chunked by the command
        bot_count = len([m for m in self.guild.members if m.bot])  # cache-ok: chunked by the command
        human_count = max(0, total_members - bot_count)
        boosts = self.guild.premium_subscription_count or 0

        info_text = (
            f"{EMOJI_REPLYCONT} **Owner:** {owner_str}\n"
            f"{EMOJI_REPLYCONT} **Created:** <t:{created_ts}:D> (<t:{created_ts}:R>)\n"
            f"{EMOJI_REPLYCONT} **Members:** `{total_members:,}` ({human_count:,} people · {bot_count:,} bots)\n"
            f"{EMOJI_REPLYCONT} **Channels:** `{len(self.guild.text_channels):,}` text · `{len(self.guild.voice_channels):,}` voice\n"
            f"{EMOJI_REPLY} **Boosts:** `{boosts:,}` (level {self.guild.premium_tier})"
        )
        container.add_item(discord.ui.TextDisplay(info_text))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Admins: use /dashboard to manage Dexel here."))
        self.add_item(container)


class ServerCommands(commands.Cog):
    """Server info card."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="server", description="Show info about this server")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def server(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        await interaction.response.defer()
        guild = interaction.guild
        await ensure_chunked(guild)
        await interaction.followup.send(view=ServerLayoutView(guild))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerCommands(bot))
