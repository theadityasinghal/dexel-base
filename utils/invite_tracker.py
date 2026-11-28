import asyncio
from datetime import datetime, timezone
import logging
from typing import Dict, Tuple, Optional, Any, List
import discord

import time

from utils.members import resolve_member

logger = logging.getLogger("dexel.invites")


class InviteTracker:
    """Enterprise-grade invite tracking engine with vanity URL & single-use recovery."""

    def __init__(self) -> None:
        # guild_id -> {invite_code: {"uses": int, "inviter_id": int, "max_uses": int, "channel_id": Optional[int]}}
        self._cache: Dict[int, Dict[str, Dict[str, Any]]] = {}
        # guild_id -> {"code": str, "uses": int}
        self._vanity_cache: Dict[int, Dict[str, Any]] = {}
        # (guild_id, member_id) -> (resolved_at, result_dict) to deduplicate multi-listener invocations
        self._recent_resolutions: Dict[Tuple[int, int], Tuple[float, Dict[str, Any]]] = {}
        self._inflight_resolutions: Dict[Tuple[int, int], asyncio.Task] = {}
        self._inflight_leaves: Dict[Tuple[int, int], asyncio.Task] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._guild_locks: Dict[int, asyncio.Lock] = {}

    def _get_guild_lock(self, guild_id: int) -> asyncio.Lock:
        if guild_id not in self._guild_locks:
            self._guild_locks[guild_id] = asyncio.Lock()
        return self._guild_locks[guild_id]

    def invalidate_config_cache(self, guild_id: int) -> None:
        """Invalidate in-memory invite and vanity cache for a guild."""
        self._cache.pop(guild_id, None)
        self._vanity_cache.pop(guild_id, None)

    def _cleanup_resolutions(self) -> None:
        now = time.monotonic()
        expired = [k for k, (ts, _) in self._recent_resolutions.items() if now - ts > 30.0]
        for k in expired:
            self._recent_resolutions.pop(k, None)

    async def update_guild_cache(self, guild: discord.Guild) -> None:
        """Fetch and cache all active invites and vanity code stats for a guild."""
        if not guild.me or not guild.me.guild_permissions.manage_guild:
            return

        try:
            invites = await guild.invites()
            guild_cache: Dict[str, Dict[str, Any]] = {}
            for inv in invites:
                inviter_id = inv.inviter.id if inv.inviter else 0
                guild_cache[inv.code] = {
                    "uses": inv.uses or 0,
                    "inviter_id": inviter_id,
                    "max_uses": inv.max_uses or 0,
                    "channel_id": inv.channel.id if inv.channel else None,
                }
            self._cache[guild.id] = guild_cache

            # Vanity URL cache
            if "VANITY_URL" in guild.features:
                try:
                    vanity = await guild.vanity_invite()
                    if vanity:
                        self._vanity_cache[guild.id] = {
                            "code": vanity.code,
                            "uses": vanity.uses or 0,
                        }
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"Failed to update invite cache for guild {guild.id}: {e}")

    async def resolve_join(
        self,
        member: discord.Member,
        db: Any,
    ) -> Dict[str, Any]:
        """
        Identify the inviter and invite code used when a member joins.
        Applies fake detection, rejoin checks, updates the ledger, and evaluates role tiers.
        Deduplicates concurrent calls for the same member join.
        """
        guild = member.guild
        self._cleanup_resolutions()

        # Deduplication check for recently finished resolutions
        res_key = (guild.id, member.id)
        if res_key in self._recent_resolutions:
            return self._recent_resolutions[res_key][1]

        # Deduplication check for resolutions currently in-flight
        if res_key in self._inflight_resolutions:
            return await self._inflight_resolutions[res_key]

        task = asyncio.create_task(self._do_resolve_join(member, db))
        self._inflight_resolutions[res_key] = task
        try:
            return await task
        finally:
            self._inflight_resolutions.pop(res_key, None)

    async def _do_resolve_join(
        self,
        member: discord.Member,
        db: Any,
    ) -> Dict[str, Any]:
        guild = member.guild
        res_key = (guild.id, member.id)
        result: Dict[str, Any] = {
            "inviter_id": None,
            "inviter": None,
            "code": None,
            "source_type": "unknown",
            "is_fake": False,
            "fake_reason": None,
            "is_rejoin": False,
        }

        # 1. Bot Join Handling
        if member.bot:
            result["source_type"] = "bot"
            if db:
                await db.record_member_join(
                    guild_id=guild.id,
                    joined_user_id=member.id,
                    inviter_id=None,
                    invite_code=None,
                    source_type="bot",
                    is_fake=False,
                    fake_reason=None,
                    is_rejoin=False,
                )
                await db.record_guild_member_count(guild.id, guild.member_count)
            self._recent_resolutions[res_key] = (time.monotonic(), result)
            return result

        # 2. Check guild permissions
        if not guild.me or not guild.me.guild_permissions.manage_guild:
            if db:
                await db.record_guild_member_count(guild.id, guild.member_count)
            return result

        config = await db.get_module_config("invites", guild.id) if db else {"enabled": True, "fake_threshold_days": 3, "dont_count_rejoins": True}
        if not config.get("enabled", True):
            if db:
                await db.record_guild_member_count(guild.id, guild.member_count)
            return result

        used_code: Optional[str] = None
        used_inviter_id: Optional[int] = None
        source_type = "unknown"

        async with self._get_guild_lock(guild.id):
            # Read the snapshot inside the lock: a join that waited here must diff against the state left by the
            # join before it, or both joins see the same increased invite.
            old_cache = self._cache.get(guild.id)
            old_vanity = self._vanity_cache.get(guild.id, {})
            # Cold cache handling: if guild cache is unprimed, prime it now and record unknown
            if old_cache is None:
                await self.update_guild_cache(guild)
                used_code = None
                used_inviter_id = None
                source_type = "unknown"
            else:
                # 3. Check Vanity URL first
                if "VANITY_URL" in guild.features:
                    try:
                        vanity = await guild.vanity_invite()
                        if vanity:
                            old_uses = old_vanity.get("uses", 0)
                            curr_uses = vanity.uses or 0
                            self._vanity_cache[guild.id] = {"code": vanity.code, "uses": curr_uses}
                            if curr_uses > old_uses:
                                source_type = "vanity"
                                used_code = vanity.code
                    except Exception:
                        pass

                # 4. Check regular invite codes
                if source_type == "unknown":
                    try:
                        current_invites = await guild.invites()
                        new_cache: Dict[str, Dict[str, Any]] = {}
                        for inv in current_invites:
                            inv_id = inv.inviter.id if inv.inviter else 0
                            uses = inv.uses or 0
                            new_cache[inv.code] = {
                                "uses": uses,
                                "inviter_id": inv_id,
                                "max_uses": inv.max_uses or 0,
                                "channel_id": inv.channel.id if inv.channel else None,
                            }

                            if inv.code in old_cache:
                                if uses > old_cache[inv.code]["uses"]:
                                    used_code = inv.code
                                    used_inviter_id = inv_id
                                    source_type = "invite"

                        # 5. Check for missing single-use or consumed invites
                        if source_type == "unknown":
                            missing_codes = set(old_cache.keys()) - set(new_cache.keys())
                            for code in missing_codes:
                                old_entry = old_cache[code]
                                max_u = old_entry.get("max_uses", 0)
                                cur_u = old_entry.get("uses", 0)
                                if max_u == 1 or (max_u > 0 and cur_u + 1 >= max_u):
                                    used_code = code
                                    used_inviter_id = old_entry.get("inviter_id")
                                    source_type = "invite"
                                    break

                        self._cache[guild.id] = new_cache
                    except Exception as e:
                        logger.debug(f"Error checking invites for guild {guild.id}: {e}")

        # 6. Evaluate Fake & Rejoin Criteria
        is_fake = False
        fake_reason: Optional[str] = None
        is_rejoin = False

        # Account age check
        fake_threshold = config.get("fake_threshold_days", 3)
        account_age_days = (datetime.now(timezone.utc) - member.created_at).total_seconds() / 86400.0
        if account_age_days < fake_threshold:
            is_fake = True
            fake_reason = f"Account age ({int(account_age_days)}d) < {fake_threshold}d"

        # Rejoin check
        if db:
            prior_join = await db.get_user_prior_join(guild.id, member.id) if hasattr(db, "get_user_prior_join") else None
            has_joined_before = prior_join is not None if prior_join is not None else await db.has_user_joined_before(guild.id, member.id)
            if has_joined_before:
                is_rejoin = True
                prior_inviter_id = prior_join.get("inviter_id") if prior_join else None
                # If rejoining under the SAME inviter who previously invited them, restore standing instead of penalizing
                if used_inviter_id and prior_inviter_id == used_inviter_id:
                    pass  # Do not mark fake: recruiter regains credit
                elif config.get("dont_count_rejoins", True):
                    is_fake = True
                    fake_reason = "Rejoin" if not fake_reason else f"{fake_reason}, Rejoin"

        # Self-invite check
        if used_inviter_id and used_inviter_id == member.id:
            is_fake = True
            fake_reason = "Self-invite"

        # 7. Resolve Inviter User Object
        inviter_user: Optional[discord.User] = None
        if used_inviter_id:
            inviter_user = await resolve_member(guild, used_inviter_id)
            if not inviter_user:
                try:
                    inviter_user = await member._state.client.fetch_user(used_inviter_id)
                except Exception:
                    pass

        # 8. Record in Database
        if db:
            await db.record_member_join(
                guild_id=guild.id,
                joined_user_id=member.id,
                inviter_id=used_inviter_id,
                invite_code=used_code,
                source_type=source_type,
                is_fake=is_fake,
                fake_reason=fake_reason,
                is_rejoin=is_rejoin,
            )
            await db.record_guild_member_count(guild.id, guild.member_count)

            # Evaluate invite roles for the inviter
            if used_inviter_id:
                task = asyncio.create_task(self.evaluate_invite_roles(guild, used_inviter_id, db))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

        result["inviter_id"] = used_inviter_id
        result["inviter"] = inviter_user
        result["code"] = used_code
        result["source_type"] = source_type
        result["is_fake"] = is_fake
        result["fake_reason"] = fake_reason
        result["is_rejoin"] = is_rejoin

        self._recent_resolutions[res_key] = (time.monotonic(), result)
        return result

    async def resolve_leave(self, member: discord.Member, db: Any) -> Optional[int]:
        """
        Record member departure, mark join ledger row as left, update leaves count,
        and re-evaluate inviter's role tiers. Deduplicates concurrent leave resolutions.
        """
        guild = member.guild
        leave_key = (guild.id, member.id)
        if leave_key in self._inflight_leaves:
            return await self._inflight_leaves[leave_key]

        # Wait for any in-flight join resolution for this same member to complete
        res_key = (guild.id, member.id)
        if res_key in self._inflight_resolutions:
            try:
                await asyncio.wait_for(asyncio.shield(self._inflight_resolutions[res_key]), timeout=5.0)
            except Exception:
                pass

        task = asyncio.create_task(self._do_resolve_leave(member, db))
        self._inflight_leaves[leave_key] = task
        try:
            return await task
        finally:
            self._inflight_leaves.pop(leave_key, None)

    async def _do_resolve_leave(self, member: discord.Member, db: Any) -> Optional[int]:
        guild = member.guild
        inviter_id: Optional[int] = None
        if db:
            inviter_id = await db.record_member_leave(guild.id, member.id)
            await db.record_guild_member_count(guild.id, guild.member_count)
            if inviter_id:
                task = asyncio.create_task(self.evaluate_invite_roles(guild, inviter_id, db))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

        return inviter_id

    async def evaluate_invite_roles(
        self,
        guild: discord.Guild,
        user_id: int,
        db: Any,
        precomputed_roles_tiers: Optional[List[Any]] = None,
        precomputed_net: Optional[int] = None,
    ) -> None:
        """Evaluate and sync role milestone tiers for a recruiter based on Net Invites."""
        if not guild.me or not guild.me.guild_permissions.manage_roles or not db:
            return

        recruiter = await resolve_member(guild, user_id)
        if not recruiter:
            return

        roles_tiers = precomputed_roles_tiers if precomputed_roles_tiers is not None else await db.get_invite_roles(guild.id)
        if not roles_tiers:
            return

        if precomputed_net is not None:
            net = precomputed_net
        else:
            user_invites = await db.get_user_invites(guild.id, user_id)
            net = user_invites.get("net", 0)

        # Evaluate which roles should be held
        bot_top_role = guild.me.top_role
        for row in roles_tiers:
            role_id = row["role_id"]
            threshold = row["threshold"]
            role = guild.get_role(role_id)
            if not role or role >= bot_top_role:
                continue

            if net >= threshold:
                if role not in recruiter.roles:
                    try:
                        await recruiter.add_roles(role, reason=f"Dexel Invite Tier ({threshold}+ net invites)")
                    except Exception:
                        pass
            else:
                if role in recruiter.roles:
                    try:
                        await recruiter.remove_roles(role, reason=f"Dexel Invite Tier Demotion (<{threshold} net invites)")
                    except Exception:
                        pass

    async def resolve_inviter(self, member: discord.Member, db: Optional[Any] = None) -> Tuple[Optional[discord.User], int]:
        """
        Backward compatible method for greetings placeholders.
        Returns (inviter_user, total_net_invites).
        """
        res = await self.resolve_join(member, db)
        inviter = res.get("inviter")
        inviter_id = res.get("inviter_id")
        total_invites = 0
        if db and inviter_id:
            stats = await db.get_user_invites(member.guild.id, inviter_id)
            total_invites = stats.get("net", 0)
        return inviter, total_invites
