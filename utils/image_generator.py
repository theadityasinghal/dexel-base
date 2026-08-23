import asyncio
import enum
import io
from pathlib import Path
from typing import Optional, Tuple
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
import discord
from config import config

class GreetingType(enum.Enum):
    join = "join"
    leave = "leave"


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

    def _hex_to_rgb(self, hex_str: str) -> tuple:
        hex_str = hex_str.lstrip("#")
        if len(hex_str) == 6:
            return tuple(int(hex_str[i : i + 2], 16) for i in (0, 2, 4)) + (255,)
        return (255, 255, 255, 255)

    def _circular_avatar_layers(
        self,
        avatar_bytes: bytes,
        size: int,
        ring_rgb: tuple,
        ring_width: int = 8,
        shadow_blur: int = 8,
    ) -> Tuple[Image.Image, Image.Image, Image.Image, int]:
        """Build (avatar, ring, shadow, ring_size) layers for a circular avatar with an accent ring."""
        supersample = 4

        avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA").resize((size, size))

        # Circular mask with anti-aliasing
        mask_big = Image.new("L", (size * supersample, size * supersample), 0)
        ImageDraw.Draw(mask_big).ellipse((0, 0, size * supersample, size * supersample), fill=255)
        mask = mask_big.resize((size, size), Image.Resampling.LANCZOS)
        avatar.putalpha(mask)

        # Colored ring around avatar
        ring_size = size + ring_width * 2
        ring_big = Image.new("RGBA", (ring_size * supersample, ring_size * supersample), (0, 0, 0, 0))
        ImageDraw.Draw(ring_big).ellipse((0, 0, ring_size * supersample, ring_size * supersample), fill=ring_rgb)
        ring = ring_big.resize((ring_size, ring_size), Image.Resampling.LANCZOS)

        hole_big = Image.new("L", (ring_size * supersample, ring_size * supersample), 0)
        inset = ring_width * supersample
        ImageDraw.Draw(hole_big).ellipse((inset, inset, ring_size * supersample - inset, ring_size * supersample - inset), fill=255)
        hole = hole_big.resize((ring_size, ring_size), Image.Resampling.LANCZOS)
        ring.putalpha(ImageChops.subtract(ring.getchannel("A"), hole))

        # Soft drop shadow
        shadow = Image.new("RGBA", (ring_size, ring_size), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).ellipse((0, 0, ring_size, ring_size), fill=(0, 0, 0, 120))
        shadow = shadow.filter(ImageFilter.GaussianBlur(shadow_blur))

        return avatar, ring, shadow, ring_size

    def _render_greeting_card(
        self,
        avatar_bytes: bytes,
        display_name: str,
        member_count: int,
        accent_color: str = "#5865F2",
    ) -> io.BytesIO:
        size = self.avatar_size
        ring_width = 8
        ring_rgb = self._hex_to_rgb(accent_color)

        avatar, ring, shadow, ring_size = self._circular_avatar_layers(
            avatar_bytes, size, ring_rgb, ring_width=ring_width, shadow_blur=8
        )

        # Load background template
        if self.background_path.exists():
            bg = Image.open(self.background_path).convert("RGBA").resize((900, 400))
        else:
            bg = Image.new("RGBA", (900, 400), (30, 30, 46, 255))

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

        try:
            font = ImageFont.truetype(str(self.font_path), font_size)
        except OSError:
            font = ImageFont.load_default()

        while draw.textlength(display_name, font=font) > max_width and font_size > 18:
            font_size -= 2
            try:
                font = ImageFont.truetype(str(self.font_path), font_size)
            except OSError:
                break

        name_w = draw.textlength(display_name, font=font)
        name_y = avatar_pos[1] + size + 30
        draw.text(((bg.width - name_w) / 2, name_y), display_name, font=font, fill="white")

        # Subtitle text
        try:
            sub_font = ImageFont.truetype(str(self.font_path), 20)
        except OSError:
            sub_font = ImageFont.load_default()

        sub_text = f"Member #{member_count}"
        sub_w = draw.textlength(sub_text, font=sub_font)
        sub_y = name_y + font_size + 8
        draw.text(((bg.width - sub_w) / 2, sub_y), sub_text, font=sub_font, fill=(220, 220, 220, 255))

        buf = io.BytesIO()
        bg.save(buf, format="PNG")
        buf.seek(0)
        return buf

    async def generate_greeting_card(
        self,
        member: discord.Member,
        accent_color: str = "#5865F2",
    ) -> io.BytesIO:
        avatar_bytes = await member.display_avatar.read()
        return await asyncio.to_thread(
            self._render_greeting_card,
            avatar_bytes,
            member.display_name,
            member.guild.member_count,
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
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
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
        m = 2  # whole-card supersampling for uniformly anti-aliased shapes and text
        width, height = 900 * m, 300 * m
        accent_rgb = self._hex_to_rgb(accent_color)
        muted = (142, 142, 153, 255)
        body = (205, 205, 214, 255)
        track = (36, 36, 41, 255)

        # Background: vertical dark gradient with a faint accent glow in the top-right corner
        top_rgb, bot_rgb = (14, 14, 16), (19, 19, 22)
        grad = Image.new("RGB", (1, height))
        px = grad.load()
        for y in range(height):
            t = y / (height - 1)
            px[0, y] = tuple(int(a + (b - a) * t) for a, b in zip(top_rgb, bot_rgb))
        card = grad.resize((width, height)).convert("RGBA")

        glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse(
            (width - 460 * m, -280 * m, width + 220 * m, 240 * m), fill=accent_rgb[:3] + (40,)
        )
        card.alpha_composite(glow.filter(ImageFilter.GaussianBlur(45 * m)))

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

        # Rank panel (right)
        panel_x0, panel_y0, panel_x1, panel_y1 = 634 * m, 58 * m, 846 * m, 194 * m
        panel_shadow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(panel_shadow).rounded_rectangle(
            (panel_x0 + 2 * m, panel_y0 + 4 * m, panel_x1 + 2 * m, panel_y1 + 4 * m),
            radius=14 * m, fill=(0, 0, 0, 110),
        )
        card.alpha_composite(panel_shadow.filter(ImageFilter.GaussianBlur(6 * m)))
        draw.rounded_rectangle(
            (panel_x0, panel_y0, panel_x1, panel_y1),
            radius=14 * m, fill=(24, 24, 28, 255), outline=(45, 45, 52, 255), width=m,
        )

        panel_cx = (panel_x0 + panel_x1) // 2
        draw.text((panel_cx, panel_y0 + 24 * m), "RANK", font=self._inter_font("Medium", 13 * m), fill=muted, anchor="mm")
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
            nxt = self._renderable(next_tier_name, "next tier")
            label = f"{points:,.0f} / {next_tier_req:,.0f} pts to {nxt}"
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

        card = card.resize((900, 300), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        card.save(buf, format="PNG")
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
