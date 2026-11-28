from __future__ import annotations

import logging
from typing import Optional
import discord
from discord import app_commands
from discord.ext import commands

from utils.translator import (
    GoogleTranslator,
    TranslationResult,
    extract_message_text,
)
from utils.transcriber import (
    AudioTranscriber,
    get_audio_attachments,
    MAX_AUDIO_SIZE_BYTES,
)
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, format_card_header

logger = logging.getLogger("dexel.translate")


class TranslateResultView(ModernV2LayoutView):
    """Modern Components V2 layout view for displaying translation results."""

    def __init__(
        self,
        result: TranslationResult,
        author: Optional[discord.User | discord.Member] = None,
        guild_id: Optional[int] = None,
        timeout: float = 600.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.result = result
        self.author = author
        self.guild_id = guild_id or (getattr(author, "guild", None).id if getattr(author, "guild", None) else None)
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        # Header Title
        src_name = self.result.source_lang_name
        tgt_name = self.result.target_lang_name
        title = f"Translation — {src_name} ➔ {tgt_name}"
        container.add_item(
            discord.ui.TextDisplay(format_card_header(title))
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Translated Content
        translated_text = self.result.translated_text.strip()
        if not translated_text:
            translated_text = "*[No translated text]*"

        # Original Text Context & Microcopy Footer
        orig_text = self.result.original_text.strip()
        if len(orig_text) > 150:
            orig_text = orig_text[:145] + "..."
        # Escape markdown characters in original preview
        orig_clean = orig_text.replace("`", "'").replace("\n", " ")

        if self.guild_id:
            try:
                from utils.censor import get_cached_censor_mode, censor_text
                c_mode = get_cached_censor_mode(self.guild_id)
                if c_mode != "off":
                    translated_text = censor_text(translated_text, mode=c_mode)
                    orig_clean = censor_text(orig_clean, mode=c_mode)
            except Exception:
                pass

        footer_text = f"-# Original ({self.result.source_lang_code}): \"{orig_clean}\""
        # A V2 message holds at most 4000 characters of text: the translation gets what the rest leaves.
        used = sum(len(i.content) for i in container.walk_children() if isinstance(i, discord.ui.TextDisplay))
        room = max(100, 3950 - used - len(footer_text))
        if len(translated_text) > room:
            translated_text = translated_text[: room - 3] + "..."

        container.add_item(discord.ui.TextDisplay(translated_text))
        container.add_item(discord.ui.Separator(visible=True))

        container.add_item(discord.ui.TextDisplay(footer_text))

        # Popular translation target options (max 25 options)
        options = [
            discord.SelectOption(label="English (en)", value="en", default=(self.result.target_lang_code == "en")),
            discord.SelectOption(label="Spanish (es)", value="es", default=(self.result.target_lang_code == "es")),
            discord.SelectOption(label="French (fr)", value="fr", default=(self.result.target_lang_code == "fr")),
            discord.SelectOption(label="German (de)", value="de", default=(self.result.target_lang_code == "de")),
            discord.SelectOption(label="Japanese (ja)", value="ja", default=(self.result.target_lang_code == "ja")),
            discord.SelectOption(label="Chinese Simplified (zh-cn)", value="zh-cn", default=(self.result.target_lang_code == "zh-cn")),
            discord.SelectOption(label="Chinese Traditional (zh-tw)", value="zh-tw", default=(self.result.target_lang_code == "zh-tw")),
            discord.SelectOption(label="Hindi (hi)", value="hi", default=(self.result.target_lang_code == "hi")),
            discord.SelectOption(label="Korean (ko)", value="ko", default=(self.result.target_lang_code == "ko")),
            discord.SelectOption(label="Russian (ru)", value="ru", default=(self.result.target_lang_code == "ru")),
            discord.SelectOption(label="Portuguese (pt)", value="pt", default=(self.result.target_lang_code == "pt")),
            discord.SelectOption(label="Italian (it)", value="it", default=(self.result.target_lang_code == "it")),
            discord.SelectOption(label="Arabic (ar)", value="ar", default=(self.result.target_lang_code == "ar")),
            discord.SelectOption(label="Dutch (nl)", value="nl", default=(self.result.target_lang_code == "nl")),
            discord.SelectOption(label="Turkish (tr)", value="tr", default=(self.result.target_lang_code == "tr")),
            discord.SelectOption(label="Vietnamese (vi)", value="vi", default=(self.result.target_lang_code == "vi")),
            discord.SelectOption(label="Indonesian (id)", value="id", default=(self.result.target_lang_code == "id")),
            discord.SelectOption(label="Thai (th)", value="th", default=(self.result.target_lang_code == "th")),
            discord.SelectOption(label="Polish (pl)", value="pl", default=(self.result.target_lang_code == "pl")),
            discord.SelectOption(label="Swedish (sv)", value="sv", default=(self.result.target_lang_code == "sv")),
            discord.SelectOption(label="Greek (el)", value="el", default=(self.result.target_lang_code == "el")),
            discord.SelectOption(label="Hebrew (he)", value="he", default=(self.result.target_lang_code == "he")),
            discord.SelectOption(label="Ukrainian (uk)", value="uk", default=(self.result.target_lang_code == "uk")),
            discord.SelectOption(label="Filipino (tl)", value="tl", default=(self.result.target_lang_code == "tl")),
            discord.SelectOption(label="Czech (cs)", value="cs", default=(self.result.target_lang_code == "cs")),
        ]

        action_row = discord.ui.ActionRow()
        select = discord.ui.Select(
            placeholder="Translate to another language...",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_language_select
        action_row.add_item(select)
        container.add_item(action_row)

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author and interaction.user.id != self.author.id:
            await interaction.response.send_message(
                "❌ Only the person who requested this translation can change the language.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_language_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        target_lang = interaction.data["values"][0]
        # We need to re-translate the original text!
        result = await GoogleTranslator.translate(
            text=self.result.original_text,
            target_lang=target_lang,
            source_lang="auto",
        )
        if result.success:
            self.result = result
            self._build_layout()
            await interaction.edit_original_response(view=self)
        else:
            err_msg = result.error or "Translation failed. Please try again."
            await interaction.followup.send(f"❌ {err_msg}", ephemeral=True)


class Translate(commands.Cog):
    """Fast, 1-click message translation powered by Google Translate."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Register Context Menu App for 1-click right-click message translation
        self.ctx_menu = app_commands.ContextMenu(
            name="Translate Message",
            callback=self.translate_context_menu,
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        )
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    async def translate_context_menu(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        """Context menu action to quickly translate any message into English."""
        # Extract text from content, embeds, Components V2 containers, polls, and forwarded snapshots
        text = extract_message_text(message)

        # If no text was found, check if the message has an audio/voice attachment
        if not text:
            audio_attachments = get_audio_attachments(message)
            if audio_attachments:
                att = audio_attachments[0]
                if att.size <= MAX_AUDIO_SIZE_BYTES:
                    await interaction.response.defer(ephemeral=True)
                    try:
                        audio_bytes = await att.read()
                        res = await AudioTranscriber.transcribe_bytes(
                            audio_bytes=audio_bytes,
                            filename=att.filename,
                            content_type=att.content_type,
                        )
                        if res.get("success"):
                            text = (res.get("text") or "").strip()
                    except Exception as e:
                        logger.warning(f"Audio transcription for translation failed: {e}")

        if not text or not text.strip():
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "⚠️ This message does not contain any readable text or supported audio to translate.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "⚠️ This message does not contain any readable text or speech to translate.",
                    ephemeral=True,
                )
            return

        text = text.strip()
        if len(text) > 3900:
            text = text[:3890] + "..."

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        result = await GoogleTranslator.translate(
            text=text,
            target_lang="en",
            source_lang="auto",
        )

        if not result.success:
            err_msg = result.error or "Translation failed. Please try again."
            await interaction.followup.send(f"❌ {err_msg}", ephemeral=True)
            return

        if interaction.guild_id:
            try:
                from utils.censor import resolve_censor_mode
                await resolve_censor_mode(self.bot, interaction.guild_id)
            except Exception:
                pass

        view = TranslateResultView(result=result, author=interaction.user, guild_id=interaction.guild_id)
        await interaction.followup.send(view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Translate(bot))
