"""The welcome, goodbye and welcome DM picture: the member's avatar and name on assets/welcome_bg.png.

One plain look for every server. `render_card` returns PNG bytes and runs the drawing in a thread.
"""

from __future__ import annotations

import asyncio
import functools
import io
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from config import config

WIDTH, HEIGHT = 900, 400
AVATAR = 180
RING = 6
FONT_DIR = config.FONT_PATH.parent


@functools.lru_cache(maxsize=1)
def _background() -> Image.Image:
    path = getattr(config, "BACKGROUND_PATH", None)
    try:
        if path and path.exists():
            return Image.open(path).convert("RGBA").resize((WIDTH, HEIGHT))
    except Exception:
        pass
    return Image.new("RGBA", (WIDTH, HEIGHT), (30, 30, 46, 255))


@functools.lru_cache(maxsize=16)
def _font(weight: str, size: int) -> ImageFont.ImageFont:
    for path in (FONT_DIR / f"Inter_24pt-{weight}.ttf", config.FONT_PATH):
        try:
            if path.exists():
                return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return ImageFont.load_default()


def _renderable(text: Optional[str], fallback: str) -> str:
    """Drop glyphs beyond U+FFFF (emoji) that the bundled Inter font can't draw."""
    cleaned = "".join(ch for ch in (text or "") if ord(ch) <= 0xFFFF).strip()
    return cleaned or fallback


def _fit(draw: ImageDraw.ImageDraw, text: str, weight: str, size: int, min_size: int, max_width: int):
    font = _font(weight, size)
    while draw.textlength(text, font=font) > max_width and size > min_size:
        size -= 2
        font = _font(weight, size)
    return font, size


def _avatar(avatar_bytes: Optional[bytes]) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(avatar_bytes or b"")).convert("RGBA").resize((AVATAR, AVATAR))
    except Exception:
        img = Image.new("RGBA", (AVATAR, AVATAR), (60, 60, 80, 255))
    mask = Image.new("L", (AVATAR, AVATAR), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, AVATAR - 1, AVATAR - 1), fill=255)
    img.putalpha(mask)
    return img


def _draw(kind: str, avatar_bytes: Optional[bytes], name: str, guild_name: str, member_count: int) -> bytes:
    canvas = _background().copy()
    draw = ImageDraw.Draw(canvas)

    ring_size = AVATAR + RING * 2
    ring_x, ring_y = (WIDTH - ring_size) // 2, 40
    draw.ellipse((ring_x, ring_y, ring_x + ring_size - 1, ring_y + ring_size - 1), fill=(255, 255, 255, 255))
    canvas.alpha_composite(_avatar(avatar_bytes), (ring_x + RING, ring_y + RING))

    headline = "Goodbye" if kind == "leave" else "Welcome"
    name_text = _renderable(name, "Member")
    server_text = _renderable(guild_name, "the server")
    max_width = WIDTH - 80

    top = ring_y + ring_size + 18
    font, size = _fit(draw, name_text, "Bold", 40, 18, max_width)
    draw.text(((WIDTH - draw.textlength(name_text, font=font)) / 2, top), name_text, font=font, fill="white")

    line = (f"{headline}, thanks for being part of {server_text}" if kind == "leave"
            else f"{headline} to {server_text}")
    if kind != "leave" and member_count:
        line += f" · member #{member_count:,}"
    sub_font, _ = _fit(draw, line, "Regular", 22, 14, max_width)
    draw.text(((WIDTH - draw.textlength(line, font=sub_font)) / 2, top + size + 10), line, font=sub_font,
              fill=(220, 220, 220, 255))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


async def render_card(kind: str, avatar_bytes: Optional[bytes], name: str, guild_name: str,
                      member_count: int) -> bytes:
    """PNG for a "join" or "leave" card (the welcome DM uses "join")."""
    return await asyncio.to_thread(_draw, kind, avatar_bytes, name, guild_name, int(member_count or 0))
