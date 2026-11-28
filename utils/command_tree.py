"""Command tree that keeps Discord's Activity Entry Point command on global sync.

Turning on Activities in the Developer Portal makes Discord create a global
Entry Point command (application command type 4, usually named "launch").
discord.py 2.7.1 does not know that type, so the stock ``CommandTree.sync()``
bulk overwrite leaves it out and Discord rejects the request, which is fatal
at startup. This tree fetches the existing global commands and sends any
Entry Point back unchanged with the rest of the payload.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional

from discord import app_commands
from discord.abc import Snowflake
from discord.app_commands import AppCommand
from discord.app_commands.errors import CommandSyncFailure, MissingApplicationID
from discord.errors import HTTPException

logger = logging.getLogger("dexel.command_tree")

# Discord's PRIMARY_ENTRY_POINT application command type (not in discord.py's enum).
ENTRY_POINT_TYPE = 4


def is_entry_point(data: Any) -> bool:
    """True for a raw application command dict of the Entry Point type."""
    return isinstance(data, dict) and data.get("type") == ENTRY_POINT_TYPE


class CommandTree(app_commands.CommandTree):
    """``app_commands.CommandTree`` whose global sync never drops the Entry Point command."""

    async def _build_payload(self, commands: list) -> List[dict]:
        translator = self.translator
        if translator:
            return [await command.get_translated_payload(self, translator) for command in commands]
        return [command.to_dict(self) for command in commands]

    async def _existing_entry_points(self, application_id: int) -> List[dict]:
        try:
            existing = await self._http.get_global_commands(application_id)
        except Exception as exc:  # network or HTTP error: sync without them
            logger.warning("Could not fetch global commands to keep the Entry Point command: %s", exc)
            return []
        return [dict(cmd) for cmd in existing or [] if is_entry_point(cmd)]

    async def sync(self, *, guild: Optional[Snowflake] = None) -> List[AppCommand]:
        if guild is not None:
            return await super().sync(guild=guild)

        application_id = self.client.application_id
        if application_id is None:
            raise MissingApplicationID

        commands = self._get_all_commands(guild=None)
        payload = await self._build_payload(commands)

        entry_points = await self._existing_entry_points(application_id)
        if entry_points:
            logger.info("Keeping %d Activity Entry Point command(s) in global sync", len(entry_points))
            payload = payload + entry_points

        try:
            data = await self._http.bulk_upsert_global_commands(application_id, payload=payload)
        except HTTPException as e:
            if e.status == 400 and e.code == 50035:
                raise CommandSyncFailure(e, commands) from None
            raise

        return [AppCommand(data=d, state=self._state) for d in data if not is_entry_point(d)]
