import asyncio
import logging
from typing import Any, Optional

import asyncpg

logger = logging.getLogger("dexel.db")


TRANSIENT_ERRORS = (
    TimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.exceptions.ConnectionDoesNotExistError,
    asyncpg.exceptions.CannotConnectNowError,
    ConnectionResetError,
    OSError,
)


class ResilientPoolProxy:
    """Resilient proxy wrapper for asyncpg.Pool.

    Automatically retries idempotent read operations (fetch, fetchrow, fetchval)
    once upon transient network drops. Write operations are intentionally not
    replayed because a connection failure can happen after PostgreSQL commits.
    """

    def __init__(self, pool: Any):
        self._pool = pool

    def __getattr__(self, item: str) -> Any:
        return getattr(self._pool, item)

    async def fetch(self, *args: Any, **kwargs: Any) -> list[asyncpg.Record]:
        try:
            return await self._pool.fetch(*args, **kwargs)
        except TRANSIENT_ERRORS as err:
            logger.warning(f"Transient DB connection error in fetch ({err}). Retrying once on fresh connection...")
            await asyncio.sleep(0.5)
            return await self._pool.fetch(*args, **kwargs)

    async def fetchrow(self, *args: Any, **kwargs: Any) -> Optional[asyncpg.Record]:
        try:
            return await self._pool.fetchrow(*args, **kwargs)
        except TRANSIENT_ERRORS as err:
            logger.warning(f"Transient DB connection error in fetchrow ({err}). Retrying once on fresh connection...")
            await asyncio.sleep(0.5)
            return await self._pool.fetchrow(*args, **kwargs)

    async def fetchval(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await self._pool.fetchval(*args, **kwargs)
        except TRANSIENT_ERRORS as err:
            logger.warning(f"Transient DB connection error in fetchval ({err}). Retrying once on fresh connection...")
            await asyncio.sleep(0.5)
            return await self._pool.fetchval(*args, **kwargs)

    async def execute(self, *args: Any, **kwargs: Any) -> str:
        # Do not retry arbitrary writes: a network failure can occur after PostgreSQL
        # commits, and replaying the statement would duplicate increments/inserts.
        return await self._pool.execute(*args, **kwargs)

    async def executemany(self, *args: Any, **kwargs: Any) -> None:
        return await self._pool.executemany(*args, **kwargs)
