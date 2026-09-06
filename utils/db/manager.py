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
):
    """Async database repository for Dexel bot using asyncpg pools connected to PostgreSQL."""

    def __init__(self, pool: Any):
        self.pool = pool if isinstance(pool, ResilientPoolProxy) else ResilientPoolProxy(pool)

    async def create_tables(self) -> None:
        """Create necessary tables for bot subsystems if they do not exist."""
        await self.pool.execute(SCHEMA_SQL)
