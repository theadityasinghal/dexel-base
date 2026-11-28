import io
import random
import urllib.parse
from typing import Optional, Dict, Any
import discord
from discord import app_commands
from discord.ext import commands
import httpx

from config import config
from utils.ai_cache import ai_cache
from utils.rate_limiter import ai_cooldown
from utils.agent.tools.image_tools import (
    SUPPORTED_IMAGE_MODELS,
    ASPECT_RATIO_PRESETS,
    ImagineView,
    build_image_attachment_embed,
)


class Imagine(commands.Cog):
    """AI Image Generation slash command powered by Pollinations AI."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="imagine",
        description="Generate high-resolution AI images with FLUX, Z-Image, Dreamshaper, or Klein",
    )
    @ai_cooldown(user_rate=1, user_per=2.0)
    @app_commands.describe(
        prompt="Detailed text description of the image to generate",
        model="AI generation model (FLUX.1 Schnell, Z-Image Turbo, Dreamshaper, Klein)",
        aspect_ratio="Aspect ratio preset (Square 1:1, Landscape 16:9, Portrait 9:16, 4:3, 3:2)",
        negative="Elements, styles, or artifacts to avoid in the generated image",
        nologo="Suppress Pollinations watermark on the generated image (default True)",
        seed="Specific random seed integer for reproducible results",
    )
    @app_commands.choices(
        model=[
            app_commands.Choice(name="FLUX.1 Schnell (High Quality • 500k tokens)", value="flux"),
            app_commands.Choice(name="Z-Image Turbo (Crisp Upscaled • 1M tokens)", value="zimage"),
            app_commands.Choice(name="Dreamshaper 8 LCM (Artistic • 25k tokens)", value="dreamshaper"),
            app_commands.Choice(name="FLUX.2 Klein 4B (Ultra Detail • 1.25M tokens)", value="klein"),
        ],
        aspect_ratio=[
            app_commands.Choice(name="Square (1:1 - 1024x1024)", value="1:1"),
            app_commands.Choice(name="Landscape (16:9 - 1280x720)", value="16:9"),
            app_commands.Choice(name="Portrait (9:16 - 720x1280)", value="9:16"),
            app_commands.Choice(name="Standard Landscape (4:3 - 1024x768)", value="4:3"),
            app_commands.Choice(name="Classic Photo (3:2 - 1080x720)", value="3:2"),
        ],
    )
    async def imagine(
        self,
        interaction: discord.Interaction,
        prompt: str,
        model: app_commands.Choice[str] = None,
        aspect_ratio: app_commands.Choice[str] = None,
        negative: Optional[str] = None,
        nologo: bool = True,
        seed: Optional[int] = None,
    ) -> None:
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))

        clean_prompt = prompt.strip()
        if not clean_prompt:
            await interaction.followup.send("Please provide a non-empty prompt.", ephemeral=True)
            return

        model_key = model.value if model else "flux"
        ratio_key = aspect_ratio.value if aspect_ratio else "1:1"
        model_info = SUPPORTED_IMAGE_MODELS.get(model_key, SUPPORTED_IMAGE_MODELS["flux"])
        token_cost = model_info["tokens"]

        # Check token quota
        db = getattr(self.bot, "db_manager", None)
        if db:
            usage = await db.get_daily_token_usage(interaction.user.id)
            if token_cost > usage["remaining"]:
                from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT
                await interaction.followup.send(
                    f"**AI token allowance exceeded.**\n\n"
                    f"{EMOJI_REPLYCONT} **Requested Model**: `{model_info['name']}` ({token_cost:,} tokens)\n"
                    f"{EMOJI_REPLYCONT} **Daily Tokens Used**: `{usage['tokens_used']:,}` / `{usage['max_limit']:,}`\n"
                    f"{EMOJI_REPLY} **Remaining Today**: `{usage['remaining']:,}` tokens\n\n"
                    f"*Tip: Try `Dreamshaper 8 LCM` (25,000 tokens) for a lightweight alternative, or wait for the daily quota reset at 00:00 UTC.*",
                    ephemeral=True,
                )
                return

        gen_seed = seed if seed is not None else random.randint(1, 999999999)
        dims = ASPECT_RATIO_PRESETS.get(ratio_key, (1024, 1024, "Square (1:1)"))
        w, h = dims[0], dims[1]

        params: Dict[str, Any] = {
            "model": model_key,
            "width": w,
            "height": h,
            "seed": gen_seed,
            "nologo": "true" if nologo else "false",
            "safe": "privacy,shield",
        }
        if negative and negative.strip():
            params["negative"] = negative.strip()

        encoded = urllib.parse.quote(clean_prompt, safe="")
        query = urllib.parse.urlencode(params)
        url = f"https://gen.pollinations.ai/image/{encoded}?{query}"

        api_key = config.POLLINATIONS_API_KEY
        if not api_key:
            await interaction.followup.send(
                "`POLLINATIONS_API_KEY` is not configured in the bot environment.",
                ephemeral=True,
            )
            return

        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "Dexel-Discord-Bot/2.0",
        }

        try:
            async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code != 200:
                    await interaction.followup.send(
                        f"Generation failed with status {resp.status_code}: `{resp.text[:150]}`",
                        ephemeral=True,
                    )
                    return
                img_bytes = resp.content
        except Exception as e:
            await interaction.followup.send(f"Failed to connect to generation service: `{e}`", ephemeral=True)
            return

        if db:
            ai_cache.record_token_consumption(db, interaction.user.id, token_cost)

        filename = f"imagine_{gen_seed}.jpg"
        file = discord.File(io.BytesIO(img_bytes), filename=filename)

        img_data = {
            "prompt": clean_prompt,
            "model": model_key,
            "model_name": model_info["name"],
            "tokens": token_cost,
            "width": w,
            "height": h,
            "seed": gen_seed,
            "negative": negative,
        }
        embed = build_image_attachment_embed(img_data, filename)
        embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)

        view = ImagineView(
            bot=self.bot,
            author_id=interaction.user.id,
            prompt=clean_prompt,
            model=model_key,
            width=w,
            height=h,
            aspect_ratio=ratio_key,
            negative=negative,
            nologo=nologo,
            seed=gen_seed,
            image_url=str(resp.url),
        )

        await interaction.followup.send(embed=embed, file=file, view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Imagine(bot))
