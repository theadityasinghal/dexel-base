"""
utils/mentions.py — Never let the bot ping something the triggering member couldn't ping themselves.

Use ``allowed_mentions_for(member, channel)`` on every send that contains member-written text
(giveaway prizes, rules, claim info, sticky text, etc.) or a member-chosen ping role.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

import discord


def can_mention_everyone(member: Any, channel: Any = None) -> bool:
    perms = None
    if channel is not None and member is not None and hasattr(channel, "permissions_for"):
        try:
            perms = channel.permissions_for(member)
        except Exception:
            perms = None
    if perms is None:
        perms = getattr(member, "guild_permissions", None)
    return bool(perms and (perms.mention_everyone or perms.administrator))


def can_mention_role(member: Any, role: Optional[discord.Role], channel: Any = None) -> bool:
    if role is None:
        return False
    if role.is_default():
        return can_mention_everyone(member, channel)
    return bool(role.mentionable) or can_mention_everyone(member, channel)


def allowed_mentions_for(
    member: Any,
    channel: Any = None,
    roles: Iterable[discord.Role] = (),
    users: bool = True,
) -> discord.AllowedMentions:
    """
    AllowedMentions limited to what ``member`` could ping by hand in ``channel``:
    @everyone/@here only with Mention Everyone, roles only if mentionable (or Mention Everyone),
    users as requested. Pass the specific roles the message is meant to ping.
    """
    allowed_roles = [r for r in roles if r is not None and not r.is_default() and can_mention_role(member, r, channel)]
    return discord.AllowedMentions(
        everyone=can_mention_everyone(member, channel),
        users=users,
        roles=allowed_roles,
        replied_user=False,
    )
