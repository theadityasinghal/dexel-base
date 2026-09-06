from __future__ import annotations

import asyncio
import enum
import functools
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import discord
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from config import config

class GreetingType(enum.Enum):
    join = "join"
    leave = "leave"


@dataclass
class LeaderboardEntry:
    """Represents a single row on a rendered Dexel leaderboard image card."""
    rank: int
    name: str
    avatar_bytes: Optional[bytes] = None
    primary_metric: str = ""
    secondary_metric: str = ""
    progress: float = 0.0
    is_caller: bool = False
    badge_text: Optional[str] = None


# Module-level RAM caches shared across all ImageGenerator instances
_TEMPLATE_CACHE: Dict[Tuple[str, str], Image.Image] = {}
_WELCOME_BG_CACHE: Optional[Image.Image] = None


@functools.lru_cache(maxsize=64)
def _get_font(path_str: str, size: int) -> ImageFont.ImageFont:
    """Thread-safe font loader with FreeType parse caching."""
    try:
        return ImageFont.truetype(path_str, size)
    except OSError:
        return ImageFont.load_default()


@functools.lru_cache(maxsize=32)
def _get_avatar_masks(size: int, ring_width: int, shadow_blur: int) -> Tuple[Image.Image, Image.Image, Image.Image, int]:
    """Precompute and memoize circular avatar alpha mask, hollow ring alpha mask, and drop shadow."""
    supersample = 2
    ring_size = size + ring_width * 2

    # Circular mask with anti-aliasing
    mask_big = Image.new("L", (size * supersample, size * supersample), 0)
    ImageDraw.Draw(mask_big).ellipse((0, 0, size * supersample, size * supersample), fill=255)
    mask = mask_big.resize((size, size), Image.Resampling.BILINEAR)

    # Hollow ring alpha mask
    outer_big = Image.new("L", (ring_size * supersample, ring_size * supersample), 0)
    ImageDraw.Draw(outer_big).ellipse((0, 0, ring_size * supersample, ring_size * supersample), fill=255)

    inset = ring_width * supersample
    inner_big = Image.new("L", (ring_size * supersample, ring_size * supersample), 0)
    ImageDraw.Draw(inner_big).ellipse((inset, inset, ring_size * supersample - inset, ring_size * supersample - inset), fill=255)

    ring_mask = ImageChops.subtract(outer_big, inner_big).resize((ring_size, ring_size), Image.Resampling.BILINEAR)

    # Soft drop shadow
    shadow = Image.new("RGBA", (ring_size, ring_size), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).ellipse((0, 0, ring_size, ring_size), fill=(0, 0, 0, 120))
    shadow = shadow.filter(ImageFilter.GaussianBlur(shadow_blur))

    return mask, ring_mask, shadow, ring_size


class ImageGenerator:
    """Thread-safe generator for custom Discord greeting card images."""

    def __init__(
        self,
        background_path: Path = config.BACKGROUND_PATH,
        font_path: Path = config.FONT_PATH,
        avatar_size: int = 200,
    ):
        self.background_path = background_path
        self.font_path = font_path
        self.avatar_size = avatar_size
        self._template_dir = self.background_path.parent / "templates"
        self._preload_default_templates()

    def _hex_to_rgb(self, hex_str: str) -> tuple:
        try:
            clean_hex = hex_str.lstrip("#")
            if len(clean_hex) == 6:
                return tuple(int(clean_hex[i : i + 2], 16) for i in (0, 2, 4)) + (255,)
        except (ValueError, TypeError):
            pass
        return (255, 255, 255, 255)

    def _preload_default_templates(self) -> None:
        """Ensure standard templates are loaded in RAM at startup, generating to disk if missing."""
        try:
            self._template_dir.mkdir(parents=True, exist_ok=True)
            default_color = "#EB459E"
            for card_type in ("leaderboard", "rank", "music", "levelup"):
                key = (card_type, default_color)
                if key not in _TEMPLATE_CACHE:
                    path = self._template_dir / f"{card_type}_default.png"
                    if path.exists():
                        try:
                            _TEMPLATE_CACHE[key] = Image.open(path).convert("RGBA")
                        except Exception:
                            bg = self._build_base_template(card_type, default_color)
                            bg.save(path, format="PNG", compress_level=3)
                            _TEMPLATE_CACHE[key] = bg
                    else:
                        bg = self._build_base_template(card_type, default_color)
                        try:
                            bg.save(path, format="PNG", compress_level=3)
                        except Exception:
                            pass
                        _TEMPLATE_CACHE[key] = bg
        except Exception:
            pass  # Fallbacks in _get_template handle errors safely

    def _get_welcome_bg(self) -> Image.Image:
        global _WELCOME_BG_CACHE
        if _WELCOME_BG_CACHE is not None:
            return _WELCOME_BG_CACHE
        if self.background_path.exists():
            _WELCOME_BG_CACHE = Image.open(self.background_path).convert("RGBA").resize((900, 400))
        else:
            _WELCOME_BG_CACHE = Image.new("RGBA", (900, 400), (30, 30, 46, 255))
        return _WELCOME_BG_CACHE

    def _build_base_template(self, card_type: str, accent_hex: str) -> Image.Image:
        """Construct the static base background for a card type, including gradients and glows."""
        if card_type == "leaderboard":
            return self._build_leaderboard_template(accent_hex)
        elif card_type == "rank":
            return self._build_rank_template(accent_hex)
        elif card_type == "music":
            return self._build_music_template(accent_hex)
        elif card_type == "levelup":
            return self._build_levelup_template(accent_hex)
        else:
            return Image.new("RGBA", (900, 600), (16, 15, 24, 255))

    def _build_leaderboard_template(self, accent_hex: str) -> Image.Image:
        m = 2
        width, height = 900 * m, 640 * m
        accent_rgb = self._hex_to_rgb(accent_hex)
        cyan = (88, 166, 255, 255)

        # 1. Dark obsidian background gradient
        top_rgb, bot_rgb = (16, 15, 24), (10, 10, 14)
        grad = Image.new("RGB", (1, height))
        px = grad.load()
        for y in range(height):
            t = y / (height - 1)
            px[0, y] = tuple(int(a + (b - a) * t) for a, b in zip(top_rgb, bot_rgb))
        card = grad.resize((width, height)).convert("RGBA")

        # 2. Ambient corner glowing orbs
        glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glow)
        glow_draw.ellipse((width - 450 * m, -200 * m, width + 150 * m, 320 * m), fill=accent_rgb[:3] + (36,))
        glow_draw.ellipse((-150 * m, height - 260 * m, 350 * m, height + 150 * m), fill=cyan[:3] + (20,))
        card.alpha_composite(glow.filter(ImageFilter.GaussianBlur(50 * m)))

        draw = ImageDraw.Draw(card)
        # Header divider
        draw.line((45 * m, 74 * m, width - 45 * m, 74 * m), fill=(36, 36, 46, 255), width=m)
        # Bottom status bar line
        draw.line((45 * m, height - 52 * m, width - 45 * m, height - 52 * m), fill=(36, 36, 46, 255), width=m)

        # 10 row progress bar background tracks
        bar_x = 142 * m
        bar_w = width - bar_x - 48 * m
        bar_h = 3 * m
        for idx in range(10):
            row_y = (84 + idx * 48) * m
            bar_y = row_y + 32 * m
            draw.rounded_rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), radius=bar_h // 2, fill=(30, 30, 38, 255))

        return card

    def _build_rank_template(self, accent_hex: str) -> Image.Image:
        m = 2
        width, height = 900 * m, 300 * m
        accent_rgb = self._hex_to_rgb(accent_hex)
        muted = (142, 142, 153, 255)

        # Background gradient
        top_rgb, bot_rgb = (14, 14, 16), (19, 19, 22)
        grad = Image.new("RGB", (1, height))
        px = grad.load()
        for y in range(height):
            t = y / (height - 1)
            px[0, y] = tuple(int(a + (b - a) * t) for a, b in zip(top_rgb, bot_rgb))
        card = grad.resize((width, height)).convert("RGBA")

        # Ambient glow
        glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse(
            (width - 460 * m, -280 * m, width + 220 * m, 240 * m), fill=accent_rgb[:3] + (40,)
        )
        card.alpha_composite(glow.filter(ImageFilter.GaussianBlur(45 * m)))

        # Rank panel (right)
        panel_x0, panel_y0, panel_x1, panel_y1 = 634 * m, 58 * m, 846 * m, 194 * m
        panel_shadow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(panel_shadow).rounded_rectangle(
            (panel_x0 + 2 * m, panel_y0 + 4 * m, panel_x1 + 2 * m, panel_y1 + 4 * m),
            radius=14 * m, fill=(0, 0, 0, 110),
        )
        card.alpha_composite(panel_shadow.filter(ImageFilter.GaussianBlur(6 * m)))

        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle(
            (panel_x0, panel_y0, panel_x1, panel_y1),
            radius=14 * m, fill=(24, 24, 28, 255), outline=(45, 45, 52, 255), width=m,
        )

        panel_cx = (panel_x0 + panel_x1) // 2
        draw.text((panel_cx, panel_y0 + 24 * m), "RANK", font=self._inter_font("Medium", 13 * m), fill=muted, anchor="mm")

        return card

    def _build_music_template(self, accent_hex: str) -> Image.Image:
        m = 2
        width, height = 900 * m, 520 * m
        pink_soft = (235, 69, 158, 255)
        cyan_soft = (88, 166, 255, 255)
        purple_soft = (163, 113, 247, 255)

        # 1. Background gradient (dark violet to deep obsidian)
        top_rgb, bot_rgb = (20, 18, 30), (12, 12, 18)
        grad = Image.new("RGB", (1, height))
        px = grad.load()
        for y in range(height):
            t = y / (height - 1)
            px[0, y] = tuple(int(a + (b - a) * t) for a, b in zip(top_rgb, bot_rgb))
        card = grad.resize((width, height)).convert("RGBA")

        # 2. Ambient glowing orbs
        glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glow)
        glow_draw.ellipse((width - 450 * m, -200 * m, width + 150 * m, 320 * m), fill=pink_soft[:3] + (38,))
        glow_draw.ellipse((-150 * m, -150 * m, 400 * m, 300 * m), fill=purple_soft[:3] + (30,))
        glow_draw.ellipse((250 * m, height - 200 * m, width - 250 * m, height + 150 * m), fill=cyan_soft[:3] + (22,))
        card.alpha_composite(glow.filter(ImageFilter.GaussianBlur(50 * m)))

        # 3. Decorative Vinyl Record Graphic in Top-Right
        vinyl_size = 190 * m
        vinyl_cx = width - 110 * m
        vinyl_cy = 90 * m
        vinyl_img = Image.new("RGBA", (vinyl_size * 2, vinyl_size * 2), (0, 0, 0, 0))
        v_draw = ImageDraw.Draw(vinyl_img)
        v_center = (vinyl_size, vinyl_size)
        v_draw.ellipse((0, 0, vinyl_size * 2, vinyl_size * 2), fill=(18, 18, 22, 220), outline=(45, 45, 55, 255), width=2 * m)
        for r_step in range(18, vinyl_size - 30, 12):
            v_draw.ellipse((v_center[0] - r_step, v_center[1] - r_step, v_center[0] + r_step, v_center[1] + r_step), outline=(32, 32, 40, 200), width=m)
        label_r = 50 * m
        v_draw.ellipse((v_center[0] - label_r, v_center[1] - label_r, v_center[0] + label_r, v_center[1] + label_r), fill=pink_soft[:3] + (200,), outline=(255, 255, 255, 220), width=2 * m)
        v_draw.ellipse((v_center[0] - 12 * m, v_center[1] - 12 * m, v_center[0] + 12 * m, v_center[1] + 12 * m), fill=(12, 12, 16, 255))
        card.alpha_composite(vinyl_img, (vinyl_cx - vinyl_size, vinyl_cy - vinyl_size))

        draw = ImageDraw.Draw(card)

        # 4. Content Panels (glass backgrounds with rounded borders)
        panel1_x0, panel1_y0 = 45 * m, 160 * m
        panel1_w, panel1_h = 385 * m, 305 * m
        panel2_x0, panel2_y0 = 450 * m, 160 * m
        panel2_w, panel2_h = 405 * m, 145 * m
        panel2_x1 = panel2_x0 + panel2_w
        panel3_x0, panel3_y0 = 450 * m, 320 * m
        panel3_w, panel3_h = 405 * m, 145 * m
        panel3_x1 = panel3_x0 + panel3_w
        panels = [
            (panel1_x0, panel1_y0, panel1_x0 + panel1_w, panel1_y0 + panel1_h),
            (panel2_x0, panel2_y0, panel2_x1, panel2_y0 + panel2_h),
            (panel3_x0, panel3_y0, panel3_x1, panel3_y0 + panel3_h),
        ]
        for p_x0, p_y0, p_x1, p_y1 in panels:
            draw.rounded_rectangle(
                (p_x0, p_y0, p_x1, p_y1),
                radius=14 * m,
                fill=(20, 20, 28, 220),
                outline=(42, 42, 54, 255),
                width=m,
            )

        # Panel static headers
        draw.text((panel1_x0 + 18 * m, panel1_y0 + 16 * m), "TOP TRACKS", font=self._inter_font("Bold", 13 * m), fill=pink_soft)
        draw.text((panel2_x0 + 18 * m, panel2_y0 + 16 * m), "TOP LISTENING FRIENDS", font=self._inter_font("Bold", 13 * m), fill=purple_soft)
        draw.text((panel3_x0 + 18 * m, panel3_y0 + 16 * m), "TOP SERVERS", font=self._inter_font("Bold", 13 * m), fill=cyan_soft)

        # 5. Decorative Bottom Waveform Visualizer
        wave_y = height - 26 * m
        wave_bars = [10, 18, 30, 22, 14, 26, 38, 20, 12, 28, 34, 18, 24, 40, 16, 28, 36, 14, 22, 32, 20, 15, 25, 35, 18, 12]
        wave_start_x = 45 * m
        bar_w = 4 * m
        bar_gap = 4 * m
        for i, b_h in enumerate(wave_bars):
            bx = wave_start_x + i * (bar_w + bar_gap)
            bh = b_h * m * 0.4
            draw.rounded_rectangle(
                (bx, wave_y - bh, bx + bar_w, wave_y),
                radius=bar_w // 2,
                fill=pink_soft[:3] + (160,),
            )

        return card

    def _build_levelup_template(self, accent_hex: str) -> Image.Image:
        m = 2
        width, height = 560 * m, 160 * m
        accent_rgb = self._hex_to_rgb(accent_hex)

        # 1. Base card with vertical dark gradient
        top_rgb, bot_rgb = (14, 14, 18), (20, 20, 26)
        grad = Image.new("RGB", (1, height))
        px = grad.load()
        for y in range(height):
            t = y / (height - 1)
            px[0, y] = tuple(int(a + (b - a) * t) for a, b in zip(top_rgb, bot_rgb))
        card = grad.resize((width, height)).convert("RGBA")

        # 2. Ambient glowing orbs
        glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glow)
        glow_draw.ellipse((-40 * m, -40 * m, 220 * m, height + 40 * m), fill=accent_rgb[:3] + (45,))
        glow_draw.ellipse((width - 180 * m, -60 * m, width + 60 * m, 180 * m), fill=accent_rgb[:3] + (25,))
        card.alpha_composite(glow.filter(ImageFilter.GaussianBlur(35 * m)))

        # 3. Rounded card mask & border
        corner_r = 18 * m
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, width, height), radius=corner_r, fill=255)
        card.putalpha(mask)

        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((m, m, width - m, height - m), radius=corner_r, outline=(48, 48, 58, 255), width=m)

        # "Level-up!" Header (static text)
        avatar_size = 96 * m
        av_x = 32 * m
        text_x = av_x + avatar_size + 28 * m
        header_font = self._inter_font("Bold", 34 * m)
        header_y = (height - avatar_size) // 2 + 4 * m
        draw.text((text_x, header_y), "Level-up!", font=header_font, fill="white")

        return card

    def _get_template(self, card_type: str, accent_color: str) -> Image.Image:
        """Fetch template from memory cache, loading from disk or generating if necessary."""
        key = (card_type, accent_color.upper())
        if key in _TEMPLATE_CACHE:
            return _TEMPLATE_CACHE[key]

        # Check disk if standard color
        if accent_color.upper() == "#EB459E":
            path = self._template_dir / f"{card_type}_default.png"
            if path.exists():
                try:
                    img = Image.open(path).convert("RGBA")
                    _TEMPLATE_CACHE[key] = img
                    return img
                except Exception:
                    pass

        # Build template and cache
        tpl = self._build_base_template(card_type, accent_color)
        if len(_TEMPLATE_CACHE) > 32:
            # Pop one non-default item to prevent unbounded memory growth
            for k in list(_TEMPLATE_CACHE.keys()):
                if k[1] != "#EB459E":
                    _TEMPLATE_CACHE.pop(k, None)
                    break
        _TEMPLATE_CACHE[key] = tpl
        return tpl

    def _circular_avatar_layers(
        self,
        avatar_bytes: bytes,
        size: int,
        ring_rgb: tuple,
        ring_width: int = 8,
        shadow_blur: int = 8,
    ) -> Tuple[Image.Image, Image.Image, Image.Image, int]:
        """Build (avatar, ring, shadow, ring_size) layers using memoized geometric masks."""
        mask, ring_mask, shadow, ring_size = _get_avatar_masks(size, ring_width, shadow_blur)

        try:
            avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA").resize((size, size))
        except Exception:
            avatar = Image.new("RGBA", (size, size), (60, 60, 80, 255))

        avatar.putalpha(mask)

        ring = Image.new("RGBA", (ring_size, ring_size), ring_rgb)
        ring.putalpha(ring_mask)

        return avatar, ring, shadow, ring_size

    def _render_greeting_card(
        self,
        avatar_bytes: bytes,
        display_name: str,
        member_count: Optional[int],
        accent_color: str = "#5865F2",
    ) -> io.BytesIO:
        size = self.avatar_size
        ring_width = 8
        ring_rgb = self._hex_to_rgb(accent_color)
        clean_name = self._renderable(display_name, "Member")

        avatar, ring, shadow, ring_size = self._circular_avatar_layers(
            avatar_bytes, size, ring_rgb, ring_width=ring_width, shadow_blur=8
        )

        # Clone preloaded background from RAM
        bg = self._get_welcome_bg().copy()

        avatar_top = 80
        ring_pos = ((bg.width - ring_size) // 2, avatar_top - ring_width)
        shadow_pos = (ring_pos[0], ring_pos[1] + 6)
        avatar_pos = ((bg.width - size) // 2, avatar_top)

        bg.alpha_composite(shadow, shadow_pos)
        bg.alpha_composite(ring, ring_pos)
        bg.alpha_composite(avatar, avatar_pos)

        draw = ImageDraw.Draw(bg)

        # Draw username text (auto-shrink font for long names)
        max_width = bg.width - 80
        font_size = 40
        font = self._inter_font("Bold", font_size)

        while draw.textlength(clean_name, font=font) > max_width and font_size > 18:
            font_size -= 2
            font = self._inter_font("Bold", font_size)

        name_w = draw.textlength(clean_name, font=font)
        name_y = avatar_pos[1] + size + 30
        draw.text(((bg.width - name_w) / 2, name_y), clean_name, font=font, fill="white")

        # Subtitle text
        sub_font = self._inter_font("Regular", 20)
        valid_count = member_count if member_count is not None else 0
        sub_text = f"Member #{valid_count}"
        sub_w = draw.textlength(sub_text, font=sub_font)
        sub_y = name_y + font_size + 8
        draw.text(((bg.width - sub_w) / 2, sub_y), sub_text, font=sub_font, fill=(220, 220, 220, 255))

        buf = io.BytesIO()
        bg.save(buf, format="PNG", compress_level=3)
        buf.seek(0)
        return buf

    async def generate_greeting_card(
        self,
        member: discord.Member,
        accent_color: str = "#5865F2",
    ) -> io.BytesIO:
        try:
            avatar_bytes = await member.display_avatar.with_format("png").with_size(256).read()
        except Exception:
            avatar_bytes = await member.display_avatar.read()

        return await asyncio.to_thread(
            self._render_greeting_card,
            avatar_bytes,
            member.display_name,
            member.guild.member_count or 0,
            accent_color,
        )

    @staticmethod
    def _renderable(text: Optional[str], fallback: str) -> str:
        """Drop glyphs beyond U+FFFF (e.g. emoji) that the bundled Inter font cannot render."""
        if not text:
            return fallback
        cleaned = "".join(ch for ch in text if ord(ch) <= 0xFFFF)
        return cleaned.strip() or fallback

    def _inter_font(self, weight: str, size: int) -> ImageFont.ImageFont:
        weight_path = self.font_path.parent / f"Inter_24pt-{weight}.ttf"
        for path in (weight_path, self.font_path):
            if path.exists():
                return _get_font(str(path), size)
        return ImageFont.load_default()

    @staticmethod
    def _fmt_voice(minutes: int) -> str:
        hours, rem = divmod(max(0, int(minutes)), 60)
        return f"{hours}h {rem}m" if hours else f"{rem}m"

    def _render_rank_card(
        self,
        avatar_bytes: bytes,
        display_name: str,
        tier_name: Optional[str],
        next_tier_name: Optional[str],
        points: float,
        window_days: int,
        next_tier_req: Optional[float],
        rank: Optional[int],
        total_ranked: int,
        message_count: int,
        voice_minutes: int,
        guild_name: str,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        m = 2  # 2x supersampling for uniformly crisp rendering
        width, height = 900 * m, 300 * m
        accent_rgb = self._hex_to_rgb(accent_color)
        muted = (142, 142, 153, 255)
        body = (205, 205, 214, 255)
        track = (36, 36, 41, 255)

        base = self._get_template("rank", accent_color)
        card = base.copy()

        # Avatar block (left)
        avatar_size = 150 * m
        avatar, ring, shadow, ring_size = self._circular_avatar_layers(
            avatar_bytes, avatar_size, accent_rgb, ring_width=8 * m, shadow_blur=7 * m
        )
        ring_pos = (54 * m - 8 * m, 67 * m - 8 * m)
        card.alpha_composite(shadow, (ring_pos[0], ring_pos[1] + 5 * m))
        card.alpha_composite(ring, ring_pos)
        card.alpha_composite(avatar, (54 * m, 67 * m))

        draw = ImageDraw.Draw(card)

        # Dynamic Rank text in panel
        panel_x0, panel_y0, panel_x1, panel_y1 = 634 * m, 58 * m, 846 * m, 194 * m
        panel_cx = (panel_x0 + panel_x1) // 2
        draw.text(
            (panel_cx, panel_y0 + 72 * m),
            f"#{rank}" if rank else "-",
            font=self._inter_font("Black", 44 * m), fill=accent_rgb, anchor="mm",
        )
        ranked_text = f"of {total_ranked:,} ranked" if total_ranked else "unranked"
        draw.text((panel_cx, panel_y0 + 114 * m), ranked_text, font=self._inter_font("Regular", 14 * m), fill=muted, anchor="mm")

        # Middle column: name, tier, progress bar toward the next activity role tier
        text_x = 258 * m
        max_text_w = 360 * m
        name = self._renderable(display_name, "Member")

        name_size = 34
        name_font = self._inter_font("Bold", name_size * m)
        while draw.textlength(name, font=name_font) > max_text_w and name_size > 18:
            name_size -= 2
            name_font = self._inter_font("Bold", name_size * m)

        name_y = 64 * m
        draw.text((text_x, name_y), name, font=name_font, fill="white")

        tier_label = f"Tier: {self._renderable(tier_name, 'None')}" if tier_name else "No tier yet"
        tier_y = name_y + (name_size + 14) * m
        draw.text((text_x, tier_y), tier_label, font=self._inter_font("Medium", 18 * m), fill=body)

        bar_x, bar_w, bar_h = text_x, 360 * m, 14 * m
        bar_y = tier_y + 34 * m
        tiers_exist = tier_name is not None or bool(next_tier_req)

        label_font = self._inter_font("Regular", 15 * m)
        if tiers_exist:
            draw.rounded_rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), radius=bar_h // 2, fill=track)
            if next_tier_req:
                pct = min(1.0, max(0.0, points / next_tier_req))
                fill_w = int(bar_w * pct)
                if fill_w >= bar_h:
                    draw.rounded_rectangle((bar_x, bar_y, bar_x + fill_w, bar_y + bar_h), radius=bar_h // 2, fill=accent_rgb)
            else:
                draw.rounded_rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), radius=bar_h // 2, fill=accent_rgb)
            label_y = bar_y + bar_h + 10 * m
        else:
            label_y = bar_y

        if next_tier_req:
            nxt = self._renderable(next_tier_name, "")
            if nxt:
                label = f"{points:,.0f} / {next_tier_req:,.0f} pts to '{nxt}'"
                while draw.textlength(label, font=label_font) > max_text_w and len(nxt) > 4:
                    nxt = nxt[:-2] + "…"
                    label = f"{points:,.0f} / {next_tier_req:,.0f} pts to '{nxt}'"
            else:
                label = f"{points:,.0f} / {next_tier_req:,.0f} pts to next tier"
        elif tier_name:
            label = f"{points:,.0f} pts - top tier reached"
        else:
            label = f"{points:,.0f} pts - no role tiers set"
        draw.text((text_x, label_y), label, font=label_font, fill=body)

        voice = self._fmt_voice(voice_minutes)
        stats = f"{message_count:,} messages - {voice} voice - last {window_days} days"
        draw.text((text_x, label_y + 27 * m), stats, font=self._inter_font("Regular", 15 * m), fill=muted)

        draw.text(
            (846 * m, 268 * m),
            f"Dexel - {self._renderable(guild_name, 'Discord')}",
            font=self._inter_font("Medium", 13 * m), fill=muted, anchor="ra",
        )

        card = card.resize((900, 300), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        card.save(buf, format="PNG", compress_level=3)
        buf.seek(0)
        return buf

    async def generate_rank_card(
        self,
        member: discord.Member,
        *,
        tier_name: Optional[str] = None,
        next_tier_name: Optional[str] = None,
        next_tier_req: Optional[float] = None,
        points: float = 0.0,
        window_days: int = 7,
        rank: Optional[int] = None,
        total_ranked: int = 0,
        message_count: int = 0,
        voice_minutes: int = 0,
        guild_name: str = "",
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        try:
            avatar_bytes = await member.display_avatar.with_format("png").with_size(256).read()
        except Exception:
            avatar_bytes = await member.display_avatar.read()

        return await asyncio.to_thread(
            self._render_rank_card,
            avatar_bytes,
            member.display_name,
            tier_name,
            next_tier_name,
            points,
            window_days,
            next_tier_req,
            rank,
            total_ranked,
            message_count,
            voice_minutes,
            guild_name,
            accent_color,
        )

    def _render_levelup_card(
        self,
        avatar_bytes: bytes,
        display_name: str,
        old_tier_name: Optional[str],
        new_tier_name: str,
        points: float = 0.0,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        m = 2
        width, height = 560 * m, 160 * m
        accent_rgb = self._hex_to_rgb(accent_color)
        muted = (150, 150, 165, 255)
        pill_bg = (28, 28, 34, 255)
        pill_border = (48, 48, 58, 255)

        base = self._get_template("levelup", accent_color)
        card = base.copy()

        # Avatar Block (Left)
        avatar_size = 96 * m
        avatar, ring, shadow, ring_size = self._circular_avatar_layers(
            avatar_bytes, avatar_size, accent_rgb, ring_width=5 * m, shadow_blur=6 * m
        )
        av_x = 32 * m
        av_y = (height - avatar_size) // 2
        ring_pos = (av_x - 5 * m, av_y - 5 * m)
        card.alpha_composite(shadow, (ring_pos[0], ring_pos[1] + 3 * m))
        card.alpha_composite(ring, ring_pos)
        card.alpha_composite(avatar, (av_x, av_y))

        draw = ImageDraw.Draw(card)

        text_x = av_x + avatar_size + 28 * m
        max_text_w = width - text_x - 30 * m
        header_y = av_y + 4 * m

        # Transition text: e.g. "Bronze • Silver" or "No Tier • Tier 1"
        clean_old = self._renderable(old_tier_name, "-") if old_tier_name else "-"
        clean_new = self._renderable(new_tier_name, "Active")
        transition_text = f"{clean_old}  •  {clean_new}"

        sub_size = 20
        sub_font = self._inter_font("SemiBold", sub_size * m)
        while draw.textlength(transition_text, font=sub_font) > max_text_w and sub_size > 13:
            sub_size -= 1
            sub_font = self._inter_font("SemiBold", sub_size * m)

        sub_y = header_y + 44 * m
        draw.text((text_x, sub_y), transition_text, font=sub_font, fill=accent_rgb)

        # Points pill badge
        pts_text = f"{points:,.0f} pts" if points else "Milestone Reached"
        pts_font = self._inter_font("Medium", 13 * m)
        pts_w = draw.textlength(pts_text, font=pts_font)
        pill_w = pts_w + 20 * m
        pill_h = 24 * m
        pill_x = text_x
        pill_y = sub_y + (sub_size + 14) * m

        draw.rounded_rectangle(
            (pill_x, pill_y, pill_x + pill_w, pill_y + pill_h),
            radius=pill_h // 2,
            fill=pill_bg,
            outline=pill_border,
            width=m,
        )
        draw.text(
            (pill_x + pill_w // 2, pill_y + pill_h // 2),
            pts_text,
            font=pts_font,
            fill=muted,
            anchor="mm",
        )

        card = card.resize((560, 160), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        card.save(buf, format="PNG", compress_level=3)
        buf.seek(0)
        return buf

    async def generate_levelup_card(
        self,
        member: discord.Member,
        *,
        old_tier_name: Optional[str] = None,
        new_tier_name: str = "Active",
        points: float = 0.0,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        try:
            avatar_bytes = await member.display_avatar.with_format("png").with_size(128).read()
        except Exception:
            avatar_bytes = await member.display_avatar.read()

        return await asyncio.to_thread(
            self._render_levelup_card,
            avatar_bytes,
            member.display_name,
            old_tier_name,
            new_tier_name,
            points,
            accent_color,
        )

    def _render_music_card(
        self,
        avatar_bytes: bytes,
        display_name: str,
        stats: Dict[str, Any],
        companion_names: Optional[Dict[int, str]] = None,
        guild_names: Optional[Dict[int, str]] = None,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        m = 2
        width, height = 900 * m, 520 * m
        muted = (142, 142, 160, 255)
        body = (215, 215, 226, 255)
        pink_soft = (235, 69, 158, 255)
        cyan_soft = (88, 166, 255, 255)
        purple_soft = (163, 113, 247, 255)

        companion_names = companion_names or {}
        guild_names = guild_names or {}

        base = self._get_template("music", accent_color)
        card = base.copy()

        # Avatar Block (Top Left)
        avatar_size = 100 * m
        avatar, ring, shadow, ring_size = self._circular_avatar_layers(
            avatar_bytes, avatar_size, pink_soft, ring_width=6 * m, shadow_blur=7 * m
        )
        av_x, av_y = 45 * m, 38 * m
        ring_pos = (av_x - 6 * m, av_y - 6 * m)
        card.alpha_composite(shadow, (ring_pos[0], ring_pos[1] + 4 * m))
        card.alpha_composite(ring, ring_pos)
        card.alpha_composite(avatar, (av_x, av_y))

        draw = ImageDraw.Draw(card)

        # Header Text & Badges
        text_x = av_x + avatar_size + 24 * m
        clean_name = self._renderable(display_name, "Music Lover")
        name_font = self._inter_font("Bold", 26 * m)
        draw.text((text_x, av_y + 4 * m), clean_name, font=name_font, fill="white")

        # Pill Badge: "MUSIC PROFILE"
        badge_text = "MUSIC PROFILE"
        badge_font = self._inter_font("Bold", 11 * m)
        badge_w = draw.textlength(badge_text, font=badge_font) + 20 * m
        badge_h = 22 * m
        badge_x = text_x + draw.textlength(clean_name, font=name_font) + 16 * m
        badge_y = av_y + 6 * m
        draw.rounded_rectangle(
            (badge_x, badge_y, badge_x + badge_w, badge_y + badge_h),
            radius=badge_h // 2,
            fill=pink_soft[:3] + (50,),
            outline=pink_soft[:3] + (180,),
            width=m,
        )
        draw.text((badge_x + 10 * m, badge_y + 4 * m), badge_text, font=badge_font, fill=pink_soft)

        # Subtitle metrics
        tot_hours = stats.get("total_hours", 0.0)
        tot_plays = stats.get("total_plays", 0)
        sub_text = f"{tot_hours:,.1f} hrs listened • {tot_plays:,} tracks played"
        draw.text((text_x, av_y + 36 * m), sub_text, font=self._inter_font("Medium", 15 * m), fill=body)

        # Panel coordinates (matching template)
        panel1_x0, panel1_y0 = 45 * m, 160 * m
        panel1_w, panel1_h = 385 * m, 305 * m
        panel2_x0, panel2_y0 = 450 * m, 160 * m
        panel2_x1 = panel2_x0 + 405 * m
        panel3_x0, panel3_y0 = 450 * m, 320 * m
        panel3_x1 = panel3_x0 + 405 * m

        # Panel 1: Top Tracks
        top_tracks = stats.get("top_tracks", [])
        if not top_tracks:
            draw.text((panel1_x0 + 18 * m, panel1_y0 + 60 * m), "No tracks played yet.", font=self._inter_font("Regular", 14 * m), fill=muted)
        else:
            rank_colors = [pink_soft, purple_soft, cyan_soft, muted, muted]
            track_y = panel1_y0 + 46 * m
            for idx, trk in enumerate(top_tracks[:4]):
                badge_bg = rank_colors[idx][:3] + (40,)
                badge_border = rank_colors[idx]
                r_num = f"{idx + 1:02d}"

                draw.rounded_rectangle(
                    (panel1_x0 + 16 * m, track_y, panel1_x0 + 44 * m, track_y + 22 * m),
                    radius=6 * m,
                    fill=badge_bg,
                    outline=badge_border,
                    width=m,
                )
                draw.text((panel1_x0 + 22 * m, track_y + 4 * m), r_num, font=self._inter_font("Bold", 11 * m), fill=badge_border)

                t_title = self._renderable(trk.get("title"), "Unknown Track")
                t_font = self._inter_font("Bold", 14 * m)
                while draw.textlength(t_title, font=t_font) > (panel1_w - 70 * m) and len(t_title) > 6:
                    t_title = t_title[:-2] + "…"
                draw.text((panel1_x0 + 52 * m, track_y + 1 * m), t_title, font=t_font, fill="white")

                t_author = self._renderable(trk.get("author"), "Artist")
                t_count = trk.get("count", 1)
                t_sub = f"{t_author} • {t_count} plays"
                s_font = self._inter_font("Regular", 12 * m)
                while draw.textlength(t_sub, font=s_font) > (panel1_w - 70 * m) and len(t_sub) > 6:
                    t_sub = t_sub[:-2] + "…"
                draw.text((panel1_x0 + 52 * m, track_y + 18 * m), t_sub, font=s_font, fill=muted)
                track_y += 62 * m

        # Panel 2: Top Listening Friends
        top_friends = stats.get("top_friends", [])
        if not top_friends:
            draw.text((panel2_x0 + 18 * m, panel2_y0 + 55 * m), "Listen with friends in VC to track buddy stats!", font=self._inter_font("Regular", 13 * m), fill=muted)
        else:
            f_y = panel2_y0 + 46 * m
            for idx, fr in enumerate(top_friends[:3]):
                cid = fr.get("companion_id", 0)
                cname = self._renderable(companion_names.get(cid) or f"User {cid}", "Friend")
                ccount = fr.get("count", 1)
                cdur_min = fr.get("duration", 0) // 60
                draw.text((panel2_x0 + 18 * m, f_y), f"• {cname}", font=self._inter_font("Bold", 13 * m), fill=body)
                draw.text((panel2_x1 - 18 * m, f_y), f"{ccount} sessions ({cdur_min}m)", font=self._inter_font("Regular", 12 * m), fill=muted, anchor="ra")
                f_y += 28 * m

        # Panel 3: Top Servers
        top_servers = stats.get("top_servers", [])
        if not top_servers:
            draw.text((panel3_x0 + 18 * m, panel3_y0 + 55 * m), "No server listen history.", font=self._inter_font("Regular", 13 * m), fill=muted)
        else:
            s_y = panel3_y0 + 46 * m
            for idx, srv in enumerate(top_servers[:3]):
                gid = srv.get("guild_id", 0)
                gname = self._renderable(guild_names.get(gid) or f"Server {gid}", "Server")
                gcount = srv.get("count", 1)
                draw.text((panel3_x0 + 18 * m, s_y), f"• {gname}", font=self._inter_font("Bold", 13 * m), fill=body)
                draw.text((panel3_x1 - 18 * m, s_y), f"{gcount} plays", font=self._inter_font("Regular", 12 * m), fill=muted, anchor="ra")
                s_y += 28 * m

        card = card.resize((900, 520), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        card.save(buf, format="PNG", compress_level=3)
        buf.seek(0)
        return buf

    async def generate_music_card(
        self,
        member: discord.Member,
        stats: Dict[str, Any],
        companion_names: Optional[Dict[int, str]] = None,
        guild_names: Optional[Dict[int, str]] = None,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        try:
            avatar_bytes = await member.display_avatar.with_format("png").with_size(128).read()
        except Exception:
            avatar_bytes = await member.display_avatar.read()

        return await asyncio.to_thread(
            self._render_music_card,
            avatar_bytes,
            member.display_name,
            stats,
            companion_names,
            guild_names,
            accent_color,
        )

    def _render_leaderboard_card(
        self,
        title: str,
        entries: List[LeaderboardEntry],
        subtitle: Optional[str] = None,
        badge_text: Optional[str] = None,
        caller_rank_text: Optional[str] = None,
        guild_name: Optional[str] = None,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        m = 2  # 2x supersampling for high-DPI anti-aliased cards
        width, height = 900 * m, 640 * m
        accent_rgb = self._hex_to_rgb(accent_color)
        muted = (142, 142, 158, 255)
        body = (215, 215, 226, 255)
        gold = (255, 215, 0, 255)
        cyan = (88, 166, 255, 255)
        pink = (235, 69, 158, 255)

        base = self._get_template("leaderboard", accent_color)
        card = base.copy()
        draw = ImageDraw.Draw(card)

        # 1. Card Header Text
        clean_title = self._renderable(title, "Leaderboard")
        title_font = self._inter_font("Bold", 22 * m)
        draw.text((45 * m, 24 * m), clean_title, font=title_font, fill="white")

        if subtitle:
            clean_sub = self._renderable(subtitle, "")
            sub_font = self._inter_font("Regular", 12 * m)
            draw.text((45 * m, 50 * m), clean_sub, font=sub_font, fill=muted)

        # Top-right pill badge
        if badge_text:
            b_text = self._renderable(badge_text.upper(), "LEADERBOARD")
            b_font = self._inter_font("Bold", 11 * m)
            b_w = draw.textlength(b_text, font=b_font) + 20 * m
            b_h = 22 * m
            b_x = width - 45 * m - b_w
            b_y = 26 * m
            draw.rounded_rectangle(
                (b_x, b_y, b_x + b_w, b_y + b_h),
                radius=b_h // 2,
                fill=accent_rgb[:3] + (40,),
                outline=accent_rgb[:3] + (180,),
                width=m,
            )
            draw.text((b_x + 10 * m, b_y + 4 * m), b_text, font=b_font, fill=accent_rgb)

        # 2. Rows (up to 10 entries)
        y_start = 84 * m
        row_height = 48 * m

        if not entries:
            draw.text(
                (width // 2, height // 2 - 20 * m),
                "No entries recorded for this leaderboard.",
                font=self._inter_font("Medium", 16 * m),
                fill=muted,
                anchor="mm",
            )
        else:
            av_size = 30 * m
            av_x = 48 * m
            for idx, entry in enumerate(entries[:10]):
                row_y = y_start + idx * row_height

                # Caller highlight row background
                if entry.is_caller:
                    draw.rounded_rectangle(
                        (42 * m, row_y - 1 * m, width - 42 * m, row_y + row_height - 3 * m),
                        radius=8 * m,
                        fill=accent_rgb[:3] + (26,),
                        outline=accent_rgb[:3] + (70,),
                        width=m,
                    )

                # Avatar ring color
                if entry.rank == 1:
                    ring_rgb = gold
                elif entry.rank == 2:
                    ring_rgb = cyan
                elif entry.rank == 3:
                    ring_rgb = pink
                else:
                    ring_rgb = (45, 45, 56, 255)

                avatar, ring, shadow, _ = self._circular_avatar_layers(
                    entry.avatar_bytes or b"", av_size, ring_rgb, ring_width=2 * m, shadow_blur=3 * m
                )
                ring_pos = (av_x - 2 * m, row_y + 4 * m - 2 * m)
                card.alpha_composite(shadow, (ring_pos[0], ring_pos[1] + 2 * m))
                card.alpha_composite(ring, ring_pos)
                card.alpha_composite(avatar, (av_x, row_y + 4 * m))

                draw = ImageDraw.Draw(card)

                # Rank Badge / Text
                rank_x = 94 * m
                rank_y = row_y + 11 * m
                if entry.rank == 1:
                    rank_color = gold
                    rank_font = self._inter_font("Black", 15 * m)
                elif entry.rank == 2:
                    rank_color = cyan
                    rank_font = self._inter_font("Black", 15 * m)
                elif entry.rank == 3:
                    rank_color = pink
                    rank_font = self._inter_font("Black", 15 * m)
                else:
                    rank_color = (165, 165, 180, 255)
                    rank_font = self._inter_font("Bold", 14 * m)

                draw.text((rank_x, rank_y), f"#{entry.rank}", font=rank_font, fill=rank_color)

                # Username
                name_x = 142 * m
                name_y = row_y + 10 * m
                name_font = self._inter_font("Bold", 14 * m)
                clean_name = self._renderable(entry.name, "Member")

                max_name_w = 260 * m
                while draw.textlength(clean_name, font=name_font) > max_name_w and len(clean_name) > 4:
                    clean_name = clean_name[:-2] + "…"

                draw.text((name_x, name_y), clean_name, font=name_font, fill="white")
                cur_x = name_x + draw.textlength(clean_name, font=name_font) + 10 * m

                # Separator dot
                draw.text((cur_x, name_y), "•", font=self._inter_font("Regular", 14 * m), fill=(100, 100, 115, 255))
                cur_x += 12 * m

                # Primary Metric
                if entry.primary_metric:
                    p_text = self._renderable(entry.primary_metric, "")
                    p_font = self._inter_font("Bold", 14 * m)
                    draw.text((cur_x, name_y), p_text, font=p_font, fill=(230, 230, 240, 255))
                    cur_x += draw.textlength(p_text, font=p_font) + 8 * m

                # Secondary Metric
                if entry.secondary_metric:
                    s_text = self._renderable(entry.secondary_metric, "")
                    s_font = self._inter_font("Regular", 12 * m)
                    max_s_w = width - cur_x - 50 * m
                    while draw.textlength(s_text, font=s_font) > max_s_w and len(s_text) > 4:
                        s_text = s_text[:-2] + "…"
                    draw.text((cur_x, name_y + 2 * m), s_text, font=s_font, fill=muted)

                # Badge on right side if custom_badge
                if entry.badge_text:
                    cb_text = self._renderable(entry.badge_text.upper(), "")
                    cb_font = self._inter_font("Bold", 10 * m)
                    cb_w = draw.textlength(cb_text, font=cb_font) + 14 * m
                    cb_h = 18 * m
                    cb_x = width - 48 * m - cb_w
                    cb_y = row_y + 9 * m
                    draw.rounded_rectangle(
                        (cb_x, cb_y, cb_x + cb_w, cb_y + cb_h),
                        radius=cb_h // 2,
                        fill=(35, 35, 45, 220),
                        outline=(60, 60, 75, 255),
                        width=m,
                    )
                    draw.text((cb_x + 7 * m, cb_y + 3 * m), cb_text, font=cb_font, fill=body)

                # Progress Bar Line (background track is pre-baked, only draw filled portion)
                bar_x = 142 * m
                bar_w = width - bar_x - 48 * m
                bar_y = row_y + 32 * m
                bar_h = 3 * m
                pct = max(0.0, min(1.0, float(entry.progress)))
                fill_w = int(bar_w * pct)
                if fill_w >= bar_h:
                    if entry.rank == 1:
                        fill_color = gold[:3] + (220,)
                    elif entry.rank == 2:
                        fill_color = cyan[:3] + (220,)
                    elif entry.rank == 3:
                        fill_color = pink[:3] + (220,)
                    else:
                        fill_color = accent_rgb[:3] + (180,)

                    draw.rounded_rectangle(
                        (bar_x, bar_y, bar_x + fill_w, bar_y + bar_h),
                        radius=bar_h // 2,
                        fill=fill_color,
                    )

        # 3. Bottom Status Bar
        left_status = caller_rank_text or "Dexel Leaderboard System"
        draw.text(
            (48 * m, height - 32 * m),
            self._renderable(left_status, ""),
            font=self._inter_font("Medium", 13 * m),
            fill=(205, 205, 218, 255),
        )

        right_branding = f"Dexel • {self._renderable(guild_name, 'Discord')}" if guild_name else "Dexel Leaderboards"
        draw.text(
            (width - 48 * m, height - 32 * m),
            right_branding,
            font=self._inter_font("Medium", 13 * m),
            fill=(130, 130, 145, 255),
            anchor="ra",
        )

        card = card.resize((900, 640), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        card.save(buf, format="PNG", compress_level=3)
        buf.seek(0)
        return buf

    async def generate_leaderboard_card(
        self,
        title: str,
        entries: List[LeaderboardEntry],
        *,
        subtitle: Optional[str] = None,
        badge_text: Optional[str] = None,
        caller_rank_text: Optional[str] = None,
        guild_name: Optional[str] = None,
        accent_color: str = "#EB459E",
    ) -> io.BytesIO:
        return await asyncio.to_thread(
            self._render_leaderboard_card,
            title,
            entries,
            subtitle=subtitle,
            badge_text=badge_text,
            caller_rank_text=caller_rank_text,
            guild_name=guild_name,
            accent_color=accent_color,
        )
