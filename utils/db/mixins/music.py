import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class MusicMixin:
    pool: Any

    # --- Music Config (Supabase) ---
    async def get_music_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve Music configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT dedicated_channel_id, last_booth_message_id, allow_global_music, autoplay, volume
            FROM music_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "dedicated_channel_id": None,
                "last_booth_message_id": None,
                "allow_global_music": True,
                "autoplay": False,
                "volume": 100,
            }

        return {
            "guild_id": guild_id,
            "dedicated_channel_id": row["dedicated_channel_id"],
            "last_booth_message_id": row["last_booth_message_id"],
            "allow_global_music": True if row["allow_global_music"] is None else bool(row["allow_global_music"]),
            "autoplay": bool(row["autoplay"]),
            "volume": int(row["volume"] or 100),
        }

    async def update_music_config(self, guild_id: int, **kwargs) -> Dict[str, Any]:
        """Update any subset of Music configuration parameters atomically."""
        allowed_columns = {
            "dedicated_channel_id",
            "last_booth_message_id",
            "allow_global_music",
            "autoplay",
            "volume",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed_columns}
        if not filtered:
            return await self.get_music_config(guild_id)

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in filtered.items():
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + ", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(filtered.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO music_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)
        return await self.get_music_config(guild_id)

    # --- Music Tracking & Stats ---
    async def record_music_listen(
        self,
        guild_id: int,
        user_id: int,
        track_title: str,
        track_author: str,
        track_uri: str,
        duration_seconds: int = 0,
        companion_ids: Optional[List[int]] = None,
    ) -> None:
        """Records a music listening event for requester and co-listeners present in VC."""
        all_listener_ids = [user_id]
        if companion_ids:
            for cid in companion_ids:
                if cid != user_id and cid not in all_listener_ids:
                    all_listener_ids.append(cid)

        for uid in all_listener_ids:
            try:
                await self.pool.execute(
                    """
                    INSERT INTO music_listens (guild_id, user_id, track_title, track_author, track_uri, duration_seconds, listened_at)
                    VALUES ($1, $2, $3, $4, $5, $6, NOW())
                    """,
                    guild_id,
                    uid,
                    track_title[:255],
                    track_author[:255],
                    track_uri[:500] if track_uri else "",
                    max(0, int(duration_seconds)),
                )
            except Exception:
                pass

        if len(all_listener_ids) > 1:
            for u in all_listener_ids:
                for c in all_listener_ids:
                    if u == c:
                        continue
                    try:
                        await self.pool.execute(
                            """
                            INSERT INTO music_co_listens (user_id, companion_id, listen_count, total_duration, last_listened_at)
                            VALUES ($1, $2, 1, $3, NOW())
                            ON CONFLICT (user_id, companion_id) DO UPDATE SET
                                listen_count = music_co_listens.listen_count + 1,
                                total_duration = music_co_listens.total_duration + $3,
                                last_listened_at = NOW()
                            """,
                            u,
                            c,
                            max(0, int(duration_seconds)),
                        )
                    except Exception:
                        pass

    async def get_user_music_stats(self, user_id: int) -> Dict[str, Any]:
        """Fetches comprehensive music profile statistics for a user."""
        summary_row = await self.pool.fetchrow(
            """
            SELECT COUNT(*) AS total_plays, COALESCE(SUM(duration_seconds), 0) AS total_seconds
            FROM music_listens
            WHERE user_id = $1
            """,
            user_id,
        )
        total_plays = int(summary_row["total_plays"]) if summary_row else 0
        total_seconds = int(summary_row["total_seconds"]) if summary_row else 0

        top_tracks_rows = await self.pool.fetch(
            """
            SELECT track_title, track_author, COUNT(*) AS play_count
            FROM music_listens
            WHERE user_id = $1
            GROUP BY track_title, track_author
            ORDER BY play_count DESC
            LIMIT 5
            """,
            user_id,
        )
        top_tracks = [
            {
                "title": r["track_title"],
                "author": r["track_author"],
                "count": int(r["play_count"]),
                "plays": int(r["play_count"]),
            }
            for r in top_tracks_rows
        ]

        top_artists_rows = await self.pool.fetch(
            """
            SELECT track_author, COUNT(*) AS artist_count
            FROM music_listens
            WHERE user_id = $1
            GROUP BY track_author
            ORDER BY artist_count DESC
            LIMIT 3
            """,
            user_id,
        )
        top_artists = [
            {"author": r["track_author"], "count": int(r["artist_count"])}
            for r in top_artists_rows
        ]

        top_servers_rows = await self.pool.fetch(
            """
            SELECT guild_id, COUNT(*) AS guild_count
            FROM music_listens
            WHERE user_id = $1
            GROUP BY guild_id
            ORDER BY guild_count DESC
            LIMIT 3
            """,
            user_id,
        )
        top_servers = [
            {"guild_id": int(r["guild_id"]), "count": int(r["guild_count"])}
            for r in top_servers_rows
        ]

        top_friends_rows = await self.pool.fetch(
            """
            SELECT companion_id, listen_count, total_duration
            FROM music_co_listens
            WHERE user_id = $1
            ORDER BY listen_count DESC
            LIMIT 3
            """,
            user_id,
        )
        top_friends = [
            {
                "user_id": int(r["companion_id"]),
                "companion_id": int(r["companion_id"]),
                "count": int(r["listen_count"]),
                "duration": int(r["total_duration"]),
            }
            for r in top_friends_rows
        ]

        return {
            "total_plays": total_plays,
            "total_seconds": total_seconds,
            "total_minutes": total_seconds // 60,
            "total_hours": round(total_seconds / 3600, 1),
            "top_tracks": top_tracks,
            "top_artists": top_artists,
            "top_servers": top_servers,
            "top_friends": top_friends,
        }

    async def get_guild_music_leaderboard(self, guild_id: Optional[int] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Retrieves top music listeners for a specific guild or globally if guild_id is None."""
        if guild_id is not None:
            rows = await self.pool.fetch(
                """
                SELECT user_id, COUNT(*) AS total_plays, COALESCE(SUM(duration_seconds), 0) AS total_seconds
                FROM music_listens
                WHERE guild_id = $1
                GROUP BY user_id
                ORDER BY total_seconds DESC, total_plays DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT user_id, COUNT(*) AS total_plays, COALESCE(SUM(duration_seconds), 0) AS total_seconds
                FROM music_listens
                GROUP BY user_id
                ORDER BY total_seconds DESC, total_plays DESC
                LIMIT $1
                """,
                limit,
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "total_plays": int(r["total_plays"]),
                "total_seconds": int(r["total_seconds"]),
                "total_minutes": int(r["total_seconds"]) // 60,
            }
            for r in rows
        ]

    async def get_guild_top_songs(self, guild_id: Optional[int] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Retrieves top played songs for a specific guild or globally if guild_id is None."""
        if guild_id is not None:
            rows = await self.pool.fetch(
                """
                SELECT track_title, track_author, COUNT(*) AS play_count
                FROM music_listens
                WHERE guild_id = $1
                GROUP BY track_title, track_author
                ORDER BY play_count DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT track_title, track_author, COUNT(*) AS play_count
                FROM music_listens
                GROUP BY track_title, track_author
                ORDER BY play_count DESC
                LIMIT $1
                """,
                limit,
            )
        return [
            {
                "title": r["track_title"],
                "author": r["track_author"],
                "play_count": int(r["play_count"]),
            }
            for r in rows
        ]

