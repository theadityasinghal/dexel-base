import logging
from typing import Any

from .base import ResilientPoolProxy
from .schema import SCHEMA_SQL
from .mixins.server import ServerMixin
from .mixins.ai import AIMixin
from .mixins.moderation import ModerationMixin
from .mixins.activity import ActivityMixin
from .mixins.giveaways import GiveawaysMixin
from .mixins.tickets import TicketsMixin
from .mixins.starboard import StarboardMixin
from .mixins.reminders import RemindersMixin
from .mixins.invites import InvitesMixin
from .mixins.feeds import FeedsMixin
from .mixins.music import MusicMixin
from .mixins.afk import AFKMixin
from .mixins.command_rules import CommandRulesMixin
from .mixins.module_config import ModuleConfigMixin
from .mixins.privacy import PrivacyMixin
from .mixins.voice_resume import VoiceResumeMixin

logger = logging.getLogger("dexel.db")


class DatabaseManager(
    ServerMixin,
    AIMixin,
    ModerationMixin,
    ActivityMixin,
    GiveawaysMixin,
    TicketsMixin,
    StarboardMixin,
    RemindersMixin,
    InvitesMixin,
    FeedsMixin,
    MusicMixin,
    AFKMixin,
    CommandRulesMixin,
    ModuleConfigMixin,
    PrivacyMixin,
    VoiceResumeMixin,
):
    """Async database repository for Dexel bot using asyncpg pools connected to PostgreSQL."""

    # Set by bot.py so cache invalidation can reach the cogs; None in scripts and tests.
    bot: Any = None

    def __init__(self, pool: Any):
        self.pool = pool if isinstance(pool, ResilientPoolProxy) else ResilientPoolProxy(pool)

    async def create_tables(self) -> None:
        """Create the tables every subsystem needs if they do not exist yet (idempotent)."""
        await self.pool.execute(SCHEMA_SQL, timeout=120)  # first run creates every table: allow it time
