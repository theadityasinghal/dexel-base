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
            SELECT dedicated_channel_id, last_booth_message_id, allow_global_music, volume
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
                "volume": 100,
            }

        return {
            "guild_id": guild_id,
            "dedicated_channel_id": row["dedicated_channel_id"],
            "last_booth_message_id": row["last_booth_message_id"],
            "allow_global_music": True if row["allow_global_music"] is None else bool(row["allow_global_music"]),
            "volume": int(row["volume"] or 100),
        }

    async def update_music_config(self, guild_id: int, **kwargs) -> Dict[str, Any]:
        """Update any subset of Music configuration parameters atomically."""
        allowed_columns = {
            "dedicated_channel_id",
            "last_booth_message_id",
            "allow_global_music",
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

    # --- Liked Songs ---
    LIKED_SONGS_LIMIT = 1000

    async def toggle_liked_song(
        self,
        user_id: int,
        *,
        track_key: str,
        title: str,
        author: str,
        uri: str,
        artwork: Optional[str] = None,
        duration_seconds: int = 0,
    ) -> Tuple[Optional[bool], int]:
        """Likes the song, or unlikes it if already liked. Returns (liked, count).

        liked is True when added, False when removed, and None when the user is at the limit.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Serialize toggles per user so the limit can't be raced past.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('music_liked'), hashtext($1::text))", str(user_id))
                removed = await conn.execute(
                    "DELETE FROM music_liked_songs WHERE user_id = $1 AND track_key = $2", user_id, track_key
                )
                count = await conn.fetchval("SELECT COUNT(*) FROM music_liked_songs WHERE user_id = $1", user_id)
                if removed != "DELETE 0":
                    return False, int(count)
                if count >= self.LIKED_SONGS_LIMIT:
                    return None, int(count)
                await conn.execute(
                    """
                    INSERT INTO music_liked_songs (user_id, track_key, title, author, uri, artwork, duration_seconds)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    user_id, track_key, title, author, uri, artwork, int(duration_seconds or 0),
                )
                return True, int(count) + 1

    async def get_liked_songs(self, user_id: int, offset: int = 0, limit: int = 10) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT track_key, title, author, uri, artwork, duration_seconds, liked_at
            FROM music_liked_songs WHERE user_id = $1
            ORDER BY liked_at DESC, track_key
            OFFSET $2 LIMIT $3
            """,
            user_id, max(0, int(offset)), max(1, min(int(limit), 1000)),
        )
        return [dict(r) for r in rows]

    async def count_liked_songs(self, user_id: int) -> int:
        return int(await self.pool.fetchval("SELECT COUNT(*) FROM music_liked_songs WHERE user_id = $1", user_id) or 0)

    async def remove_liked_song(self, user_id: int, track_key: str) -> bool:
        res = await self.pool.execute(
            "DELETE FROM music_liked_songs WHERE user_id = $1 AND track_key = $2", user_id, track_key
        )
        return res != "DELETE 0"

    # --- Saved Playlists ---
    SAVED_PLAYLISTS_LIMIT = 100
    _CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

    @staticmethod
    def playlist_limits() -> Tuple[int, int]:
        """(max playlists per member, max songs per playlist)."""
        import hyperparams

        return hyperparams.PLAYLISTS_MAX_PER_USER, hyperparams.PLAYLIST_MAX_SONGS

    def _new_share_code(self) -> str:
        import secrets

        return "".join(secrets.choice(self._CODE_ALPHABET) for _ in range(8))

    _PLAYLIST_COLS = """
        p.id, p.owner_id, p.name, p.share_code, p.source, p.created_at, p.updated_at,
        (SELECT COUNT(*) FROM music_playlist_songs s WHERE s.playlist_id = p.id) AS song_count,
        (SELECT COALESCE(SUM(duration_seconds), 0) FROM music_playlist_songs s WHERE s.playlist_id = p.id) AS total_seconds
    """

    async def create_playlist(self, owner_id: int, name: str, source: str = "dexel") -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Creates a playlist. Returns (playlist, None) or (None, "limit" | "name_taken")."""
        name = name.strip()[:100]
        max_lists, _, _ = await self.playlist_limits(owner_id)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('music_playlists'), hashtext($1::text))", str(owner_id))
                count = await conn.fetchval("SELECT COUNT(*) FROM music_playlists WHERE owner_id = $1", owner_id)
                if count >= max_lists:
                    return None, "limit"
                taken = await conn.fetchval(
                    "SELECT 1 FROM music_playlists WHERE owner_id = $1 AND lower(name) = lower($2)", owner_id, name
                )
                if taken:
                    return None, "name_taken"
                for _ in range(5):
                    code = self._new_share_code()
                    if not await conn.fetchval("SELECT 1 FROM music_playlists WHERE share_code = $1", code):
                        break
                row = await conn.fetchrow(
                    "INSERT INTO music_playlists (owner_id, name, share_code, source) VALUES ($1, $2, $3, $4) RETURNING id",
                    owner_id, name, code, source,
                )
        return await self.get_playlist(int(row["id"])), None

    async def rename_playlist(self, owner_id: int, playlist_id: int, name: str) -> Optional[str]:
        """Renames an owned playlist. Returns None on success, else "not_found" or "name_taken"."""
        name = name.strip()[:100]
        async with self.pool.acquire() as conn:
            try:
                async with conn.transaction():
                    taken = await conn.fetchval(
                        "SELECT 1 FROM music_playlists WHERE owner_id = $1 AND lower(name) = lower($2) AND id <> $3",
                        owner_id, name, playlist_id,
                    )
                    if taken:
                        return "name_taken"
                    res = await conn.execute(
                        "UPDATE music_playlists SET name = $3, updated_at = NOW() WHERE id = $1 AND owner_id = $2",
                        playlist_id, owner_id, name,
                    )
            except asyncpg.UniqueViolationError:  # renamed at the same moment elsewhere
                return "name_taken"
        return None if res != "UPDATE 0" else "not_found"

    async def delete_playlist(self, owner_id: int, playlist_id: int) -> bool:
        res = await self.pool.execute("DELETE FROM music_playlists WHERE id = $1 AND owner_id = $2", playlist_id, owner_id)
        return res != "DELETE 0"

    async def get_playlist(self, playlist_id: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(f"SELECT {self._PLAYLIST_COLS} FROM music_playlists p WHERE p.id = $1", playlist_id)
        return dict(row) if row else None

    async def get_playlist_by_code(self, code: str) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            f"SELECT {self._PLAYLIST_COLS} FROM music_playlists p WHERE p.share_code = $1", code.strip().upper()[:16]
        )
        return dict(row) if row else None

    async def list_playlists(self, owner_id: int) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            f"SELECT {self._PLAYLIST_COLS} FROM music_playlists p WHERE p.owner_id = $1 ORDER BY p.updated_at DESC, p.id DESC",
            owner_id,
        )
        return [dict(r) for r in rows]

    async def list_saved_playlists(self, user_id: int) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            f"""
            SELECT {self._PLAYLIST_COLS} FROM music_saved_playlists v
            JOIN music_playlists p ON p.id = v.playlist_id
            WHERE v.user_id = $1 ORDER BY v.saved_at DESC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def is_playlist_saved(self, user_id: int, playlist_id: int) -> bool:
        return bool(await self.pool.fetchval(
            "SELECT 1 FROM music_saved_playlists WHERE user_id = $1 AND playlist_id = $2", user_id, playlist_id
        ))

    async def toggle_saved_playlist(self, user_id: int, playlist_id: int) -> Optional[bool]:
        """Saves someone else's playlist to the user's library, or unsaves it. None when at the limit."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('music_saved'), hashtext($1::text))", str(user_id))
                removed = await conn.execute(
                    "DELETE FROM music_saved_playlists WHERE user_id = $1 AND playlist_id = $2", user_id, playlist_id
                )
                if removed != "DELETE 0":
                    return False
                count = await conn.fetchval("SELECT COUNT(*) FROM music_saved_playlists WHERE user_id = $1", user_id)
                if count >= self.SAVED_PLAYLISTS_LIMIT:
                    return None
                await conn.execute(
                    "INSERT INTO music_saved_playlists (user_id, playlist_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                    user_id, playlist_id,
                )
                return True

    async def get_playlist_songs(self, playlist_id: int, offset: int = 0, limit: int = 10) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT track_key, title, author, uri, artwork, duration_seconds, position
            FROM music_playlist_songs WHERE playlist_id = $1
            ORDER BY position, added_at OFFSET $2 LIMIT $3
            """,
            playlist_id, max(0, int(offset)), max(1, min(int(limit), 1000)),
        )
        return [dict(r) for r in rows]

    async def add_playlist_songs(self, owner_id: int, playlist_id: int, songs: List[Dict[str, Any]]) -> Optional[Tuple[int, int, int]]:
        """Appends songs to an owned playlist. Returns (added, already_there, over_limit), or None if not the owner.

        Each song dict has track_key, title, author, uri, artwork, duration_seconds.
        """
        _, max_songs, _ = await self.playlist_limits(owner_id)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('music_playlist'), hashtext($1::text))", str(playlist_id))
                owner = await conn.fetchval("SELECT owner_id FROM music_playlists WHERE id = $1", playlist_id)
                if owner != owner_id:
                    return None
                existing = {r["track_key"] for r in await conn.fetch(
                    "SELECT track_key FROM music_playlist_songs WHERE playlist_id = $1", playlist_id
                )}
                pos = await conn.fetchval(
                    "SELECT COALESCE(MAX(position), 0) FROM music_playlist_songs WHERE playlist_id = $1", playlist_id
                )
                added = dupes = over = 0
                rows = []
                for song in songs:
                    key = str(song.get("track_key") or "")[:300]
                    if not key or key in existing:
                        dupes += 1
                        continue
                    if len(existing) >= max_songs:
                        over += 1
                        continue
                    existing.add(key)
                    pos += 1
                    added += 1
                    rows.append((
                        playlist_id, key, pos,
                        str(song.get("title") or "Unknown")[:300], str(song.get("author") or "Unknown")[:300],
                        str(song.get("uri") or "")[:500], song.get("artwork"), int(song.get("duration_seconds") or 0),
                    ))
                if rows:
                    await conn.executemany(
                        """
                        INSERT INTO music_playlist_songs
                            (playlist_id, track_key, position, title, author, uri, artwork, duration_seconds)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING
                        """,
                        rows,
                    )
                    await conn.execute("UPDATE music_playlists SET updated_at = NOW() WHERE id = $1", playlist_id)
                return added, dupes, over

    async def remove_playlist_song(self, owner_id: int, playlist_id: int, track_key: str) -> bool:
        res = await self.pool.execute(
            """
            DELETE FROM music_playlist_songs s USING music_playlists p
            WHERE s.playlist_id = p.id AND p.id = $1 AND p.owner_id = $2 AND s.track_key = $3
            """,
            playlist_id, owner_id, track_key,
        )
        return res != "DELETE 0"

    # --- Server play history (/music history) ---
    PLAY_HISTORY_KEEP = 200

    async def record_play_history(
        self, guild_id: int, *, track_key: str, title: str, author: str, uri: str,
        artwork: Optional[str] = None, duration_seconds: int = 0, requested_by: Optional[int] = None,
    ) -> None:
        """One row per song started (music_plays). Retention lives in the governance sweep: 60 days, except the
        newest PLAY_HISTORY_KEEP per server, which /music history shows."""
        try:
            await self.pool.execute(
                """
                INSERT INTO music_plays (guild_id, track_key, title, author, uri, artwork, duration_seconds, requested_by)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                guild_id, track_key[:300], title[:300], author[:300], (uri or "")[:500], artwork,
                int(duration_seconds or 0), requested_by or None,
            )
        except Exception as e:
            logger.debug(f"Error recording play for guild {guild_id}: {e}")

    async def get_play_history(self, guild_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT track_key, title, author, uri, artwork, duration_seconds, requested_by, played_at
            FROM music_plays WHERE guild_id = $1 ORDER BY played_at DESC LIMIT $2
            """,
            guild_id, max(1, min(int(limit), self.PLAY_HISTORY_KEEP)),
        )
        return [dict(r) for r in rows]

    # --- Music stats (music_plays, last 60 days) ---
    async def get_user_music_stats(self, user_id: int) -> Dict[str, Any]:
        """Fetches comprehensive music profile statistics for a user."""
        summary_row = await self.pool.fetchrow(
            """
            SELECT COUNT(*) AS total_plays, COALESCE(SUM(duration_seconds), 0) AS total_seconds
            FROM music_plays
            WHERE requested_by = $1 AND played_at > NOW() - INTERVAL '60 days'
            """,
            user_id,
        )
        total_plays = int(summary_row["total_plays"]) if summary_row else 0
        total_seconds = int(summary_row["total_seconds"]) if summary_row else 0

        top_tracks_rows = await self.pool.fetch(
            """
            SELECT title AS track_title, author AS track_author, COUNT(*) AS play_count
            FROM music_plays
            WHERE requested_by = $1 AND played_at > NOW() - INTERVAL '60 days'
            GROUP BY title, author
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
            SELECT author AS track_author, COUNT(*) AS artist_count
            FROM music_plays
            WHERE requested_by = $1 AND played_at > NOW() - INTERVAL '60 days'
            GROUP BY author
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
            FROM music_plays
            WHERE requested_by = $1 AND played_at > NOW() - INTERVAL '60 days'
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

        # Co-listening social graph is deprecated for Discord/GDPR privacy compliance
        top_friends: List[Dict[str, Any]] = []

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
                SELECT requested_by AS user_id, COUNT(*) AS total_plays, COALESCE(SUM(duration_seconds), 0) AS total_seconds
                FROM music_plays
                WHERE guild_id = $1 AND requested_by IS NOT NULL AND played_at > NOW() - INTERVAL '60 days'
                GROUP BY requested_by
                ORDER BY total_seconds DESC, total_plays DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT requested_by AS user_id, COUNT(*) AS total_plays, COALESCE(SUM(duration_seconds), 0) AS total_seconds
                FROM music_plays
                WHERE requested_by IS NOT NULL AND played_at > NOW() - INTERVAL '60 days'
                GROUP BY requested_by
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
                SELECT title AS track_title, author AS track_author, COUNT(*) AS play_count
                FROM music_plays
                WHERE guild_id = $1 AND played_at > NOW() - INTERVAL '60 days'
                GROUP BY title, author
                ORDER BY play_count DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT title AS track_title, author AS track_author, COUNT(*) AS play_count
                FROM music_plays
                WHERE played_at > NOW() - INTERVAL '60 days'
                GROUP BY title, author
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

