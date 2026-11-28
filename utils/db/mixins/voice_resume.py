import json
import logging
from typing import Any, Dict, List

logger = logging.getLogger("dexel.db")


def _payload(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}
    return {}


class VoiceResumeMixin:
    """Live voice state (music player, /talk chat) saved so it can resume after a restart."""

    pool: Any

    async def save_voice_state(self, guild_id: int, kind: str, channel_id: int, payload: Dict[str, Any]) -> None:
        await self.pool.execute(
            """
            INSERT INTO voice_resume_state (guild_id, kind, channel_id, payload, updated_at)
            VALUES ($1, $2, $3, $4::jsonb, NOW())
            ON CONFLICT (guild_id, kind) DO UPDATE
            SET channel_id = EXCLUDED.channel_id, payload = EXCLUDED.payload, updated_at = NOW()
            """,
            int(guild_id), kind, int(channel_id), json.dumps(payload),
        )

    async def load_voice_states(self, kind: str, max_age_seconds: int) -> List[Dict[str, Any]]:
        """Rows of one kind saved within the last `max_age_seconds`."""
        rows = await self.pool.fetch(
            """
            SELECT guild_id, channel_id, payload, EXTRACT(EPOCH FROM (NOW() - updated_at)) AS age
            FROM voice_resume_state
            WHERE kind = $1 AND updated_at > NOW() - make_interval(secs => $2)
            """,
            kind, float(max_age_seconds),
        )
        return [
            {
                "guild_id": int(r["guild_id"]),
                "channel_id": int(r["channel_id"]),
                "payload": _payload(r["payload"]),
                "age": float(r["age"] or 0),
            }
            for r in rows
        ]

    async def delete_voice_state(self, guild_id: int, kind: str) -> None:
        await self.pool.execute(
            "DELETE FROM voice_resume_state WHERE guild_id = $1 AND kind = $2", int(guild_id), kind
        )

    async def delete_stale_voice_states(self, kind: str, max_age_seconds: int) -> None:
        await self.pool.execute(
            "DELETE FROM voice_resume_state WHERE kind = $1 AND updated_at <= NOW() - make_interval(secs => $2)",
            kind, float(max_age_seconds),
        )
