from __future__ import annotations

import logging
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands

from utils.transcriber import (
    AudioTranscriber,
    get_audio_attachments,
    is_audio_attachment,
    is_voice_message,
    MAX_AUDIO_SIZE_BYTES,
)
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView

logger = logging.getLogger("dexel.transcribe")


class TranscriptionView(ModernV2LayoutView):
    """Modern Components V2 confirmation view for transcribed audio messages."""

    def __init__(
        self,
        author_id: int,
        text: str,
        is_voice: bool = True,
        user: Optional[discord.User | discord.Member] = None,
    ):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.text = text
        self.is_voice = is_voice
        self.user = user
        self._build_layout()

    def _build_layout(self, status: Optional[str] = None) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        title = "Voice Note" if self.is_voice else "Audio Message"
        if self.user:
            container.add_item(discord.ui.TextDisplay(f"### 🎙️ {title} — {self.user.display_name}"))
        else:
            container.add_item(discord.ui.TextDisplay(f"### 🎙️ {title}"))

        formatted_text = self.text.strip() if self.text.strip() else "*[Silence or no speech detected]*"
        container.add_item(discord.ui.TextDisplay(formatted_text if len(formatted_text) <= 3900 else formatted_text[:3890] + "..."))

        if status == "confirmed":
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("-# ✅ Transcription Confirmed"))
        elif status == "rejected":
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("-# ❌ Parsing wrong • Retry requested"))
        else:
            container.add_item(discord.ui.Separator(visible=True))
            row = discord.ui.ActionRow()
            yes_btn = discord.ui.Button(label="Yes", emoji="✅", style=discord.ButtonStyle.success)
            yes_btn.callback = self._on_yes
            row.add_item(yes_btn)

            no_btn = discord.ui.Button(label="No", emoji="❌", style=discord.ButtonStyle.danger)
            no_btn.callback = self._on_no
            row.add_item(no_btn)
            container.add_item(row)

        self.add_item(container)

    async def _on_yes(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the author of this audio message can confirm.", ephemeral=True)
            return
        self._build_layout("confirmed")
        self.stop()
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass

    async def _on_no(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the author of this audio message can reject.", ephemeral=True)
            return
        self._build_layout("rejected")
        self.stop()
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            pass


def build_transcription_embed(
    text: str,
    is_voice: bool = True,
    user: Optional[discord.User | discord.Member] = None,
) -> discord.Embed:
    """Construct a clean, minimal, and compact Discord Embed for the transcription result."""
    title = "Voice Note" if is_voice else "Audio Message"
    color = COLOR_DEFAULT

    formatted_text = text.strip() if text.strip() else "*[Silence or no speech detected]*"

    embed = discord.Embed(
        title=title,
        description=formatted_text if len(formatted_text) <= 4000 else formatted_text[:3990] + "...",
        color=color,
    )

    if user:
        embed.set_author(name=user.display_name, icon_url=user.display_avatar.url)

    return embed


class Transcribe(commands.Cog):
    """Automatic and on-demand audio and voice message speech-to-text transcription."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Register Context Menu
        self.ctx_menu = app_commands.ContextMenu(
            name="Transcribe Audio",
            callback=self.transcribe_context_menu,
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        )
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    async def _get_db(self):
        if hasattr(self.bot, "get_db"):
            return self.bot.get_db()
        return getattr(self.bot, "db_manager", None)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Listen for voice notes and audio messages in server channels and auto-transcribe."""
        if message.author.bot:
            return

        audio_attachments = get_audio_attachments(message)
        if not audio_attachments:
            return

        # Check guild configuration if inside a server
        if message.guild:
            bot_member = message.guild.me or message.guild.get_member(self.bot.user.id)  # cache-ok: Dexel itself
            if bot_member and hasattr(message.channel, "permissions_for"):
                perms = message.channel.permissions_for(bot_member)
                can_send = perms.send_messages_in_threads if isinstance(message.channel, discord.Thread) else perms.send_messages
                if not (perms.view_channel and can_send and perms.embed_links):
                    return

            db = await self._get_db()
            if db:
                enabled = await db.get_guild_transcribe_setting(message.guild.id)
                if not enabled:
                    return

                # If this is a designated AI channel, skip auto-transcription here
                # because AIChat cog handles voice messages conversationally
                ai_config = await db.get_ai_config(message.guild.id)
                if ai_config and ai_config.get("channel_id") == message.channel.id:
                    return

        # Process each audio attachment
        for att in audio_attachments:
            if att.size > MAX_AUDIO_SIZE_BYTES:
                continue

            try:
                audio_bytes = await att.read()
            except Exception as e:
                logger.warning(f"Failed to read audio attachment {att.filename}: {e}")
                continue

            # Transcribe via Groq Whisper
            res = await AudioTranscriber.transcribe_bytes(
                audio_bytes=audio_bytes,
                filename=att.filename,
                content_type=att.content_type,
            )

            if not res.get("success"):
                logger.debug(f"Transcription failed for {att.filename}: {res.get('error')}")
                continue

            transcribed_text = res.get("text", "")
            if not transcribed_text:
                continue

            is_voice = is_voice_message(att)
            view = TranscriptionView(
                author_id=message.author.id,
                text=transcribed_text,
                is_voice=is_voice,
                user=message.author,
            )

            try:
                await message.channel.send(
                    view=view,
                    reference=message.to_reference(fail_if_not_exists=False),
                    mention_author=False,
                )
            except discord.HTTPException as err:
                logger.warning(f"Could not send transcription reply: {err}")

    @app_commands.command(name="transcribe", description="Transcribe an audio file or voice message to text using Whisper")
    @app_commands.describe(
        file="The audio file or voice message attachment to transcribe",
        language="Optional ISO language code or name (e.g. en, es, fr, hi, ja)",
    )
    async def transcribe_command(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        language: Optional[str] = None,
    ) -> None:
        """Slash command for manual audio transcription."""
        if not is_audio_attachment(file):
            await interaction.response.send_message(
                "The provided file is not a recognized audio format.\n"
                "Supported formats include: `.ogg`, `.mp3`, `.wav`, `.m4a`, `.flac`, `.webm`, `.mp4`, `.aac`.",
                ephemeral=True,
            )
            return

        if file.size > MAX_AUDIO_SIZE_BYTES:
            await interaction.response.send_message(
                f"File size exceeds maximum limit of 25 MB ({file.size / (1024 * 1024):.1f} MB).",
                ephemeral=True,
            )
            return

        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(thinking=True, ephemeral=should_be_ephemeral(interaction))

        try:
            audio_bytes = await file.read()
        except Exception as e:
            await interaction.followup.send(f"Failed to download audio file: {e}")
            return

        res = await AudioTranscriber.transcribe_bytes(
            audio_bytes=audio_bytes,
            filename=file.filename,
            content_type=file.content_type,
            language=language,
        )
        if not res.get("success"):
            await interaction.followup.send(f"Transcription failed: {res.get('error')}")
            return

        text = res.get("text", "")
        is_voice = is_voice_message(file)
        view = TranscriptionView(
            author_id=interaction.user.id,
            text=text,
            is_voice=is_voice,
            user=interaction.user,
        )
        await interaction.followup.send(view=view)

    async def transcribe_context_menu(self, interaction: discord.Interaction, message: discord.Message) -> None:
        """Context menu action to transcribe audio or voice notes from any message."""
        audio_attachments = get_audio_attachments(message)
        if not audio_attachments:
            await interaction.response.send_message(
                "This message does not contain any supported audio files or voice notes.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=False)

        att = audio_attachments[0]
        if att.size > MAX_AUDIO_SIZE_BYTES:
            await interaction.followup.send(
                f"Audio file exceeds maximum limit of 25 MB ({att.size / (1024 * 1024):.1f} MB).",
                ephemeral=True,
            )
            return

        try:
            audio_bytes = await att.read()
        except Exception as e:
            await interaction.followup.send(f"Failed to download audio file: {e}", ephemeral=True)
            return

        res = await AudioTranscriber.transcribe_bytes(
            audio_bytes=audio_bytes,
            filename=att.filename,
            content_type=att.content_type,
        )

        if not res.get("success"):
            await interaction.followup.send(f"❌ Transcription failed: {res.get('error')}", ephemeral=True)
            return

        text = res.get("text", "")
        is_voice = is_voice_message(att)
        view = TranscriptionView(
            author_id=message.author.id,
            text=text,
            is_voice=is_voice,
            user=message.author,
        )
        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Transcribe(bot))

