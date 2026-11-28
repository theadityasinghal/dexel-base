import io
import random
import time
import urllib.parse
from typing import Dict, Any, Optional
import discord
from discord.ext import commands
import httpx

from config import config
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.ui import COLOR_DEFAULT
from utils.ai_cache import ai_cache

SUPPORTED_IMAGE_MODELS: Dict[str, Dict[str, Any]] = {
    "flux": {
        "id": "flux",
        "name": "FLUX.1 Schnell",
        "tokens": 500_000,
        "description": "High-quality, photorealistic and balanced image generation.",
    },
    "zimage": {
        "id": "zimage",
        "name": "Z-Image Turbo",
        "tokens": 1_000_000,
        "description": "Fast generation with crisp upscaled output.",
    },
    "dreamshaper": {
        "id": "dreamshaper",
        "name": "Dreamshaper 8 LCM",
        "tokens": 25_000,
        "description": "Artistic, stylized, and creative illustration generation (super lightweight token cost).",
    },
    "klein": {
        "id": "klein",
        "name": "FLUX.2 Klein 4B",
        "tokens": 1_250_000,
        "description": "FLUX.2 Klein 4B model for intricate detail and high fidelity.",
    },
}

ASPECT_RATIO_PRESETS = {
    "1:1": (1024, 1024, "Square (1:1)"),
    "16:9": (1280, 720, "Landscape (16:9)"),
    "9:16": (720, 1280, "Portrait (9:16)"),
    "4:3": (1024, 768, "Standard (4:3)"),
    "3:2": (1080, 720, "Photo (3:2)"),
}


def build_image_attachment_embed(img_data: Dict[str, Any], filename: str) -> discord.Embed:
    """Build a rich Discord embed showcasing the generated image and metadata."""
    model_name = img_data.get("model_name", "AI Model")
    prompt = img_data.get("prompt", "")
    w = img_data.get("width", 1024)
    h = img_data.get("height", 1024)
    seed = img_data.get("seed")
    tokens = img_data.get("tokens", 0)
    negative = img_data.get("negative")

    embed = discord.Embed(
        title="AI Generated Image",
        description=f"**Prompt:** {prompt}",
        color=COLOR_DEFAULT,
    )
    embed.set_image(url=f"attachment://{filename}")
    embed.add_field(name="Model", value=f"`{model_name}`", inline=True)
    embed.add_field(name="Dimensions", value=f"`{w}x{h}`", inline=True)
    if seed is not None:
        embed.add_field(name="Seed", value=f"`{seed}`", inline=True)
    if tokens:
        embed.add_field(name="Token Cost", value=f"`{tokens:,}` tokens", inline=True)
    if negative:
        embed.add_field(name="Negative Prompt", value=f"*{negative[:150]}*", inline=False)
    embed.set_footer(text="Dexel AI Image Engine • Powered by Pollinations")
    return embed


class ImagineView(discord.ui.View):
    """Interactive view for generated images with regenerate and download buttons."""

    def __init__(
        self,
        bot: Optional[commands.Bot] = None,
        author_id: Optional[int] = None,
        prompt: str = "",
        model: str = "flux",
        width: int = 1024,
        height: int = 1024,
        aspect_ratio: str = "1:1",
        negative: Optional[str] = None,
        nologo: bool = True,
        seed: Optional[int] = None,
        image_url: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=180.0)
        self.bot = bot
        self.author_id = author_id
        self.prompt = prompt
        self.model = model
        self.width = width
        self.height = height
        self.aspect_ratio = aspect_ratio
        self.negative = negative
        self.nologo = nologo
        self.seed = seed
        self.image_url = image_url

        if image_url:
            self.add_item(
                discord.ui.Button(
                    label="View Full Res",
                    style=discord.ButtonStyle.link,
                    url=image_url,
                )
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id and interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who requested this image can regenerate it.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Regenerate", style=discord.ButtonStyle.primary)
    async def regenerate(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

        db = getattr(self.bot, "db_manager", None)
        model_info = SUPPORTED_IMAGE_MODELS.get(self.model, SUPPORTED_IMAGE_MODELS["flux"])
        token_cost = model_info["tokens"]

        if db:
            usage = await db.get_daily_token_usage(interaction.user.id)
            total_available = usage.get("total_remaining", usage.get("remaining", 0))
            if token_cost > total_available:
                await interaction.followup.send(
                    f"Token limit reached. Generating with **{model_info['name']}** requires `{token_cost:,}` tokens. "
                    f"You have `{total_available:,}` tokens available (`{usage['remaining']:,}` daily). "
                    f"Tokens reset daily at 00:00 UTC or you can configure personal API keys with `/ai keys`.",
                    ephemeral=True,
                )
                return

        new_seed = random.randint(1, 999999999)
        params: Dict[str, Any] = {
            "model": self.model,
            "width": self.width,
            "height": self.height,
            "seed": new_seed,
            "nologo": "true" if self.nologo else "false",
            "safe": "privacy,shield",
        }
        if self.negative and self.negative.strip():
            params["negative"] = self.negative.strip()

        encoded = urllib.parse.quote(self.prompt, safe="")
        query = urllib.parse.urlencode(params)
        url = f"https://gen.pollinations.ai/image/{encoded}?{query}"

        api_key = config.POLLINATIONS_API_KEY
        if not api_key:
            await interaction.followup.send(
                "❌ `POLLINATIONS_API_KEY` is not configured in the bot environment.",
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
                        f"❌ Generation failed with status {resp.status_code}.",
                        ephemeral=True,
                    )
                    return
                img_bytes = resp.content
        except Exception as e:
            await interaction.followup.send(f"❌ Generation request failed: `{e}`", ephemeral=True)
            return

        if db:
            ai_cache.record_token_consumption(db, interaction.user.id, token_cost)

        filename = f"imagine_{new_seed}.jpg"
        file = discord.File(io.BytesIO(img_bytes), filename=filename)

        img_data = {
            "prompt": self.prompt,
            "model": self.model,
            "model_name": model_info["name"],
            "tokens": token_cost,
            "width": self.width,
            "height": self.height,
            "seed": new_seed,
            "negative": self.negative,
        }
        embed = build_image_attachment_embed(img_data, filename)
        embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)

        new_view = ImagineView(
            bot=self.bot,
            author_id=self.author_id,
            prompt=self.prompt,
            model=self.model,
            width=self.width,
            height=self.height,
            aspect_ratio=self.aspect_ratio,
            negative=self.negative,
            nologo=self.nologo,
            seed=new_seed,
            image_url=str(resp.url),
        )
        await interaction.followup.send(embed=embed, file=file, view=new_view)


@registry.register(
    name="generate_image",
    description=(
        "Generate high-quality AI images, illustrations, concept art, graphics, or avatars from a descriptive text prompt using Pollinations AI. "
        "Supported models: 'flux' (FLUX.1 Schnell, 500k tokens), 'zimage' (Z-Image Turbo, 1M tokens), 'dreamshaper' (Dreamshaper 8 LCM, 25k tokens), 'klein' (FLUX.2 Klein 4B, 1.25M tokens)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Detailed text prompt describing the image to generate.",
            },
            "model": {
                "type": "string",
                "enum": ["flux", "zimage", "dreamshaper", "klein"],
                "description": "The image generation model to use. Defaults to 'flux'.",
            },
            "width": {
                "type": "integer",
                "description": "Image width in pixels (e.g. 512, 768, 1024, 1280, default 1024).",
            },
            "height": {
                "type": "integer",
                "description": "Image height in pixels (e.g. 512, 768, 1024, 1280, default 1024).",
            },
            "seed": {
                "type": "integer",
                "description": "Optional random seed integer for reproducible generation.",
            },
            "negative": {
                "type": "string",
                "description": "Optional elements, styles, or artifacts to avoid in the generated image.",
            },
            "nologo": {
                "type": "boolean",
                "description": "Whether to suppress the Pollinations watermark (default true).",
            },
        },
        "required": ["prompt"],
    },
    category="external",
    subagent="general",
    mutation=True,  # spends the member's allowance: several calls in one reply run one after another
)
async def generate_image(
    ctx: ToolContext,
    prompt: str,
    model: str = "flux",
    width: int = 1024,
    height: int = 1024,
    seed: Optional[int] = None,
    negative: Optional[str] = None,
    nologo: bool = True,
) -> Dict[str, Any]:
    """Generates an image via Pollinations AI, tracks token usage, and stores image for Discord presentation."""
    clean_prompt = prompt.strip()
    if not clean_prompt:
        return {"error": "Prompt cannot be empty."}

    clean_model = model.strip().lower() if model else "flux"
    if clean_model not in SUPPORTED_IMAGE_MODELS:
        clean_model = "flux"

    model_info = SUPPORTED_IMAGE_MODELS[clean_model]
    token_cost = model_info["tokens"]

    # 1. Check token limit if database is available
    if ctx.db and hasattr(ctx.db, "get_daily_token_usage"):
        try:
            usage = await ai_cache.get_daily_token_usage(ctx.db, ctx.author_id)
            total_available = usage.get("total_remaining", usage.get("remaining", 0))
            if token_cost > total_available:
                return {
                    "error": (
                        f"AI token allowance exceeded. Generating an image with **{model_info['name']}** requires `{token_cost:,}` tokens, "
                        f"but you only have `{total_available:,}` tokens available (`{usage['remaining']:,}` daily)."
                    ),
                    "recovery_hint": "Try 'dreamshaper' (25,000 tokens), or wait for the daily reset at 00:00 UTC.",
                }
        except Exception as e:
            logger.warning(f"[generate_image] Could not check the AI allowance: {e}")
            return {"error": "I couldn't check your AI allowance right now. Try again in a moment."}

    # 2. Build request parameters
    clamped_width = min(max(256, int(width)), 2048) if width else 1024
    clamped_height = min(max(256, int(height)), 2048) if height else 1024
    gen_seed = seed if seed is not None else random.randint(1, 999999999)

    params: Dict[str, Any] = {
        "model": clean_model,
        "width": clamped_width,
        "height": clamped_height,
        "seed": gen_seed,
        "nologo": "true" if nologo else "false",
        "safe": "privacy,shield",
    }
    if negative and negative.strip():
        params["negative"] = negative.strip()

    encoded_prompt = urllib.parse.quote(clean_prompt, safe="")
    query_str = urllib.parse.urlencode(params)
    url = f"https://gen.pollinations.ai/image/{encoded_prompt}?{query_str}"

    api_key = config.POLLINATIONS_API_KEY
    if not api_key:
        return {
            "error": "POLLINATIONS_API_KEY is not configured in the bot environment.",
            "recovery_hint": "Please set POLLINATIONS_API_KEY in your .env file or hosting environment.",
        }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Dexel-Discord-Bot/2.0",
    }

    try:
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                return {
                    "error": f"Pollinations image generation failed with HTTP {resp.status_code}: {resp.text[:200]}",
                    "recovery_hint": "Try a different prompt or model ('flux', 'zimage', 'dreamshaper', 'klein').",
                }
            image_bytes = resp.content
    except Exception as e:
        return {
            "error": f"Failed to connect to image generation API: {str(e)}",
            "recovery_hint": "External API connection timed out. Please try again shortly.",
        }

    # 3. Deduct/record token usage
    if ctx.db and hasattr(ctx.db, "add_token_usage"):
        try:
            ai_cache.record_token_consumption(ctx.db, ctx.author_id, token_cost)
        except Exception:
            pass

    # 4. Attach image payload to context for Discord delivery
    if "generated_images" not in ctx.extra:
        ctx.extra["generated_images"] = []

    ctx.extra["generated_images"].append({
        "bytes": image_bytes,
        "mime": resp.headers.get("content-type", "image/jpeg"),
        "prompt": clean_prompt,
        "model": clean_model,
        "model_name": model_info["name"],
        "tokens": token_cost,
        "width": clamped_width,
        "height": clamped_height,
        "seed": gen_seed,
        "negative": negative,
        "nologo": nologo,
        "url": str(resp.url),
    })

    # Attach interactive ImagineView to context
    if not ctx.attached_view:
        ctx.attached_view = ImagineView(
            bot=ctx.bot,
            author_id=ctx.author_id,
            prompt=clean_prompt,
            model=clean_model,
            width=clamped_width,
            height=clamped_height,
            negative=negative,
            nologo=nologo,
            seed=gen_seed,
            image_url=str(resp.url),
        )

    return {
        "status": "success",
        "prompt": clean_prompt,
        "model": clean_model,
        "model_name": model_info["name"],
        "tokens_charged": token_cost,
        "width": clamped_width,
        "height": clamped_height,
        "seed": gen_seed,
        "message": (
            f"Successfully generated high-resolution image using {model_info['name']} ({token_cost:,} tokens). "
            "The image is automatically rendered with interactive buttons on Discord. "
            "IMPORTANT: Do NOT include raw markdown image links, URLs, or '[Generated Image](url)' in your text response."
        ),
    }


@registry.register(
    name="list_image_models",
    description="List all available AI image generation models in Dexel with token costs, strengths, and descriptions.",
    parameters={"type": "object", "properties": {}},
    category="external",
    subagent="general",
)
async def list_image_models(ctx: ToolContext) -> Dict[str, Any]:
    """Returns the list of supported image generation models."""
    return {
        "status": "success",
        "models": [
            {
                "model_id": k,
                "name": v["name"],
                "tokens": v["tokens"],
                "description": v["description"],
            }
            for k, v in SUPPORTED_IMAGE_MODELS.items()
        ],
        "default_model": "flux",
    }
