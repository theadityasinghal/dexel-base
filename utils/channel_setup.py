"""Checklist helpers for 1-Click setups: make sure a channel lets a role or member do what it needs.

They look at effective permissions first and only write an overwrite when something is
actually missing, so running a setup on an already-working channel makes no API calls.
"""

from typing import Iterable, List, Union

import discord

PERM_LABELS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "read_message_history": "Read Message History",
    "embed_links": "Embed Links",
    "attach_files": "Attach Files",
    "manage_messages": "Manage Messages",
}

Target = Union[discord.Role, discord.Member]


class ChannelSetupError(Exception):
    """A setup step that could not be done; the message is shown to the admin as-is."""


def perm_label(name: str) -> str:
    return PERM_LABELS.get(name, name.replace("_", " ").title())


def missing_access(channel: discord.abc.GuildChannel, target: Target, perms: Iterable[str]) -> List[str]:
    """Permission names (attribute style) that `target` lacks in `channel`."""
    effective = channel.permissions_for(target)
    return [p for p in perms if not getattr(effective, p, False)]


async def ensure_access(
    channel: discord.abc.GuildChannel,
    target: Target,
    perms: Iterable[str],
    reason: str,
) -> bool:
    """Allow any of `perms` that `target` is missing in `channel`. Returns True when it wrote an overwrite.

    Keeps the target's other overwrite values. Raises ChannelSetupError when Dexel may not edit it.
    """
    missing = missing_access(channel, target, perms)
    if not missing:
        return False
    overwrite = channel.overwrites_for(target)
    overwrite.update(**{p: True for p in missing})
    try:
        await channel.set_permissions(target, overwrite=overwrite, reason=reason)
    except discord.Forbidden:
        who = "@everyone" if isinstance(target, discord.Role) and target.is_default() else getattr(target, "mention", "Dexel")
        raise ChannelSetupError(
            f"I couldn't fix permissions for {who} in {channel.mention}. "
            "Give me **Manage Channels** and **Manage Roles**, then try again."
        )
    return True
