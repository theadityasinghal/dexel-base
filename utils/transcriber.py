from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import discord
import httpx

from config import config

logger = logging.getLogger("dexel.transcriber")

# Supported audio extensions and MIME types for Groq Whisper
SUPPORTED_AUDIO_EXTENSIONS = {
    ".ogg",
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
    ".webm",
    ".aac",
    ".mpga",
    ".mp4",
    ".oga",
    ".opus",
}

# Maximum supported audio file size for Groq transcription (25MB)
MAX_AUDIO_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB


def is_voice_message(attachment: discord.Attachment) -> bool:
    """Check whether a Discord attachment is specifically a voice message."""
    # discord.py Attachment.is_voice_message() or flags check
    try:
        if hasattr(attachment, "is_voice_message") and callable(attachment.is_voice_message):
            if attachment.is_voice_message():
                return True
    except Exception:
        pass

    try:
        if hasattr(attachment, "flags") and getattr(attachment.flags, "voice_message", False):
            return True
    except Exception:
        pass

    if attachment.filename.startswith("voice-message") or attachment.filename.startswith("voice_message"):
        return True

    return False


def is_audio_attachment(attachment: discord.Attachment) -> bool:
    """Check whether a Discord attachment is an audio file or voice message."""
    if is_voice_message(attachment):
        return True

    if attachment.content_type:
        c_type = attachment.content_type.lower()
        if c_type.startswith("audio/") or c_type in ("video/ogg", "video/webm", "video/mp4"):
            return True

    ext = Path(attachment.filename).suffix.lower()
    return ext in SUPPORTED_AUDIO_EXTENSIONS


def get_audio_attachments(message: discord.Message) -> List[discord.Attachment]:
    """Extract all audio/voice attachments from a message that are within the size limit."""
    audio_atts = []
    for att in (getattr(message, "attachments", None) or []):
        if is_audio_attachment(att):
            audio_atts.append(att)
    return audio_atts


class AudioTranscriber:
    """Asynchronous Groq Whisper speech-to-text service."""

    TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
    TRANSLATION_URL = "https://api.groq.com/openai/v1/audio/translations"

    DEFAULT_MODEL = "whisper-large-v3-turbo"
    TRANSLATION_MODEL = "whisper-large-v3"

    @classmethod
    def get_api_key(cls) -> str:
        return config.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")

    @classmethod
    async def _transcribe_with_gemini(
        cls,
        audio_bytes: bytes,
        content_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fallback audio transcription using Google Gemini multimodal audio."""
        try:
            from google import genai
            from google.genai import types
            key = config.GOOGLE_LLM_API or os.getenv("GOOGLE_LLM_API", "")
            if not key:
                return {
                    "success": False,
                    "text": "",
                    "error": "No LLM API key configured for audio transcription.",
                }

            client = genai.Client(api_key=key)
            mime = (content_type or "audio/ogg").split(";")[0].strip().lower()
            if not mime.startswith("audio/") and not mime.startswith("video/"):
                mime = "audio/ogg"

            part = types.Part.from_bytes(data=audio_bytes, mime_type=mime)
            prompt = (
                "Transcribe the spoken words in this audio recording accurately and verbatim. "
                "Output ONLY the transcribed plain text. Do not include commentary, timestamps, or formatting. "
                "If the audio contains no intelligible speech, return an empty string."
            )

            response = await client.aio.models.generate_content(
                model="gemini-3.1-flash-lite",
                contents=[part, prompt],
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(
                        thinking_level=types.ThinkingLevel.LOW
                    )
                ),
            )

            text = (response.text or "").strip()
            if text:
                return {
                    "success": True,
                    "text": text,
                    "language": None,
                    "duration": None,
                    "segments": [],
                    "model": "gemini-3.1-flash-lite",
                    "error": None,
                }
            return {
                "success": False,
                "text": "",
                "error": "No clear speech detected in audio.",
            }
        except Exception as e:
            logger.error(f"[AudioTranscriber] Gemini audio transcription fallback error: {e}")
            return {
                "success": False,
                "text": "",
                "error": f"Audio transcription failed: {e}",
            }

    @classmethod
    async def transcribe_bytes(
        cls,
        audio_bytes: bytes,
        filename: str = "audio.ogg",
        content_type: Optional[str] = None,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        model: str = DEFAULT_MODEL,
        temperature: float = 0.0,
        timeout: float = 45.0,
    ) -> Dict[str, Any]:
        """
        Transcribes audio bytes to text using Groq Whisper, with automatic Gemini Audio fallback.
        """
        if len(audio_bytes) > MAX_AUDIO_SIZE_BYTES:
            return {
                "success": False,
                "text": "",
                "error": f"Audio file is too large ({len(audio_bytes) / (1024 * 1024):.1f} MB). Max supported size is 25 MB.",
            }

        api_key = cls.get_api_key()
        if not api_key:
            # Fallback directly to Gemini multimodal audio on cloud
            return await cls._transcribe_with_gemini(audio_bytes, content_type)

        mime = content_type or "audio/ogg"
        if not mime.startswith("audio/") and not mime.startswith("video/"):
            mime = "audio/ogg"

        # Prepare multipart data
        files = {
            "file": (filename or "audio.ogg", audio_bytes, mime),
        }
        data: Dict[str, Any] = {
            "model": model,
            "response_format": "verbose_json",
            "temperature": str(temperature),
        }

        if language:
            data["language"] = language.strip().lower()
        if prompt:
            data["prompt"] = prompt[:224]

        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "DexelBot/1.0",
        }

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    cls.TRANSCRIPTION_URL,
                    headers=headers,
                    files=files,
                    data=data,
                )

            if response.status_code == 200:
                result = response.json()
                transcribed_text = (result.get("text") or "").strip()
                detected_lang = result.get("language")
                duration = result.get("duration")
                segments = result.get("segments", [])

                return {
                    "success": True,
                    "text": transcribed_text,
                    "language": detected_lang,
                    "duration": duration,
                    "segments": segments,
                    "model": model,
                    "error": None,
                }

            logger.warning(f"Groq speech-to-text returned {response.status_code}, falling back to Gemini audio...")
            return await cls._transcribe_with_gemini(audio_bytes, content_type)

        except Exception as e:
            logger.warning(f"Groq transcription error ({e}), falling back to Gemini audio...")
            return await cls._transcribe_with_gemini(audio_bytes, content_type)

    @classmethod
    async def translate_bytes(
        cls,
        audio_bytes: bytes,
        filename: str = "audio.ogg",
        content_type: Optional[str] = None,
        prompt: Optional[str] = None,
        model: str = TRANSLATION_MODEL,
        temperature: float = 0.0,
        timeout: float = 45.0,
    ) -> Dict[str, Any]:
        """
        Translates spoken audio to English text using Groq's Whisper API.
        """
        api_key = cls.get_api_key()
        if not api_key:
            return {
                "success": False,
                "text": "",
                "error": "Groq API key is not configured.",
            }

        if len(audio_bytes) > MAX_AUDIO_SIZE_BYTES:
            return {
                "success": False,
                "text": "",
                "error": "Audio file exceeds the 25 MB limit.",
            }

        mime = content_type or "audio/ogg"
        files = {
            "file": (filename or "audio.ogg", audio_bytes, mime),
        }
        data: Dict[str, Any] = {
            "model": model,
            "response_format": "json",
            "temperature": str(temperature),
        }

        if prompt:
            data["prompt"] = prompt[:224]

        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "DexelBot/1.0",
        }

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    cls.TRANSLATION_URL,
                    headers=headers,
                    files=files,
                    data=data,
                )

            if response.status_code == 200:
                result = response.json()
                return {
                    "success": True,
                    "text": (result.get("text") or "").strip(),
                    "model": model,
                    "error": None,
                }

            error_msg = f"Groq translation error ({response.status_code})"
            try:
                err_json = response.json()
                if "error" in err_json:
                    error_msg = err_json["error"].get("message", error_msg) if isinstance(err_json["error"], dict) else str(err_json["error"])
            except Exception:
                error_msg = response.text or error_msg

            return {
                "success": False,
                "text": "",
                "error": error_msg,
            }

        except Exception as e:
            logger.error(f"Error during audio translation: {e}", exc_info=True)
            return {
                "success": False,
                "text": "",
                "error": str(e),
            }
