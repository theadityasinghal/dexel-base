"""Shared helpers for the admin hub (/dashboard) and other first-contact surfaces."""

import logging
from typing import Any

import discord
from discord.ext import commands

from utils.ui import create_v2_card_view

logger = logging.getLogger("dexel.onboarding")

AI_CHANNEL_STEPS = (
    "**How to set up AI chat:**\n"
    "1. Make a channel just for AI (not #general or your main chat: I reply to every message there).\n"
    "2. Run `/ai config` and pick that channel as the AI chat channel.\n"
    "3. Send a message there. Add `--ignore` to a message to make me skip it."
)


def is_server_admin(user: Any, key: str = "dashboard_panel") -> bool:
    """True when the member passes permissions.json ``core.components.<key>`` (Manage Server by default)."""
    from utils.permissions import check as perm_check

    if not hasattr(user, "guild_permissions"):
        return False
    return perm_check(user, "core", "components", key)[0]


def get_db(bot: commands.Bot) -> Any:
    db = getattr(bot, "db_manager", None)
    if not db and getattr(bot, "db_pool", None):
        from utils.db import DatabaseManager
        db = DatabaseManager(bot.db_pool)
    return db


def build_dashboard_denied_view() -> discord.ui.LayoutView:
    return create_v2_card_view(
        title="Dexel Dashboard",
        description="Only members with **Manage Server** can open the dashboard. Ask an admin, or run `/help` to see what I can do.",
    )
