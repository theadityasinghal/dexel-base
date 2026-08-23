import asyncio
from datetime import datetime, timezone
import logging
from typing import Dict, Tuple, Optional, Any, List
import discord

logger = logging.getLogger("dexel.invites")


class InviteTracker:
    """Enterprise-grade invite tracking engine with vanity URL & audit log recovery."""

    def __init__(self) -> None:
        # guild_id -> {invite_code: {"uses": int, "inviter_id": int, "max_uses": int, "channel_id": Optional[int]}}
        self._cache: Dict[int, Dict[str, Dict[str, Any]]] = {}
        # guild_id -> {"code": str, "uses": int}
        self._vanity_cache: Dict[int, Dict[str, Any]] = {}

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
        """
        guild = member.guild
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
            return result

        # 2. Check guild permissions
        if not guild.me or not guild.me.guild_permissions.manage_guild:
            if db:
                await db.record_guild_member_count(guild.id, guild.member_count)
            return result

        config = await db.get_invite_config(guild.id) if db else {"enabled": True, "fake_threshold_days": 3, "dont_count_rejoins": True}
        if not config.get("enabled", True):
            if db:
                await db.record_guild_member_count(guild.id, guild.member_count)
            return result

        old_cache = self._cache.get(guild.id, {})
        old_vanity = self._vanity_cache.get(guild.id, {})

        used_code: Optional[str] = None
        used_inviter_id: Optional[int] = None
        source_type = "unknown"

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
                    elif uses > 0:
                        used_code = inv.code
                        used_inviter_id = inv_id
                        source_type = "invite"

                self._cache[guild.id] = new_cache

                # 5. Audit Log Fallback for single-use / deleted codes
                if source_type == "unknown" and guild.me.guild_permissions.view_audit_log:
                    try:
                        async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.invite_delete):
                            # If an invite was deleted just now and had max_uses == 1
                            if entry.extra and getattr(entry.extra, "uses", 0) >= 1:
                                if entry.user and not entry.user.bot:
                                    used_inviter_id = entry.user.id
                                    used_code = getattr(entry.target, "code", "Single-Use")
                                    source_type = "invite"
                                    break
                    except Exception:
                        pass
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
            has_joined_before = await db.has_user_joined_before(guild.id, member.id)
            if has_joined_before:
                is_rejoin = True
                if config.get("dont_count_rejoins", True):
                    is_fake = True
                    fake_reason = "Rejoin" if not fake_reason else f"{fake_reason}, Rejoin"

        # Self-invite check
        if used_inviter_id and used_inviter_id == member.id:
            is_fake = True
            fake_reason = "Self-invite"

        # 7. Resolve Inviter User Object
        inviter_user: Optional[discord.User] = None
        if used_inviter_id:
            inviter_user = guild.get_member(used_inviter_id)
            if not inviter_user:
                try:
                    inviter_user = await guild.fetch_member(used_inviter_id)
                except Exception:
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
                asyncio.create_task(self.evaluate_invite_roles(guild, used_inviter_id, db))

        result["inviter_id"] = used_inviter_id
        result["inviter"] = inviter_user
        result["code"] = used_code
        result["source_type"] = source_type
        result["is_fake"] = is_fake
        result["fake_reason"] = fake_reason
        result["is_rejoin"] = is_rejoin

        return result

    async def resolve_leave(self, member: discord.Member, db: Any) -> Optional[int]:
        """
        Record member departure, mark join ledger row as left, update leaves count,
        and re-evaluate inviter's role tiers.
        """
        guild = member.guild
        inviter_id: Optional[int] = None
        if db:
            inviter_id = await db.record_member_leave(guild.id, member.id)
            await db.record_guild_member_count(guild.id, guild.member_count)
            if inviter_id:
                asyncio.create_task(self.evaluate_invite_roles(guild, inviter_id, db))

        return inviter_id

    async def evaluate_invite_roles(self, guild: discord.Guild, user_id: int, db: Any) -> None:
        """Evaluate and sync role milestone tiers for a recruiter based on Net Invites."""
        if not guild.me or not guild.me.guild_permissions.manage_roles or not db:
            return

        recruiter = guild.get_member(user_id)
        if not recruiter:
            return

        roles_tiers = await db.get_invite_roles(guild.id)
        if not roles_tiers:
            return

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
