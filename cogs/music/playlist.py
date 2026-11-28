"""/playlist: personal, shareable playlists, and imports from Spotify, YouTube and JioSaavn.

Part of the music module (gates and permissions). Playback goes through the Music cog.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.music.music_ui import LikedSongsView, sanitize_title
from cogs.music.playlist_ui import PlaylistListView, PlaylistView, _create_named
from utils.rate_limiter import command_cooldown
from utils.ui import create_v2_card_view

logger = logging.getLogger("dexel.music.playlists")

LIKED = "liked"


@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
class Playlists(commands.GroupCog, name="playlist", description="Your playlists: make, import, share and play them."):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _music(self) -> Any:
        return self.bot.get_cog("Music")

    async def _db(self) -> Any:
        cog = self._music()
        return await cog._get_db() if cog else None

    async def _unavailable(self, interaction: discord.Interaction) -> None:
        card = create_v2_card_view(title="Playlists Unavailable", description="Playlists can't be loaded right now. Try again later.")
        if interaction.response.is_done():
            await interaction.followup.send(view=card, ephemeral=True)
        else:
            await interaction.response.send_message(view=card, ephemeral=True)

    async def _visible(self, user_id: int, value: str) -> Optional[Dict[str, Any]]:
        """A playlist the user owns or saved, from an autocomplete value (its id)."""
        db = await self._db()
        if not db or not value.isdigit():
            return None
        pl = await db.get_playlist(int(value))
        if not pl:
            return None
        if pl["owner_id"] == user_id or await db.is_playlist_saved(user_id, int(pl["id"])):
            return pl
        return None

    async def _owned(self, interaction: discord.Interaction, value: str) -> Optional[Dict[str, Any]]:
        pl = await self._visible(interaction.user.id, value)
        if not pl or pl["owner_id"] != interaction.user.id:
            card = create_v2_card_view(title="Playlist Not Found", description="Pick one of your playlists from the list.")
            await interaction.response.send_message(view=card, ephemeral=True)
            return None
        return pl

    async def _choices(self, interaction: discord.Interaction, current: str, *, liked: bool, owned_only: bool) -> List[app_commands.Choice[str]]:
        db = await self._db()
        if not db:
            return []
        uid = interaction.user.id
        lists = await db.list_playlists(uid)
        if not owned_only:
            lists += await db.list_saved_playlists(uid)
        needle = (current or "").lower().strip()
        out: List[app_commands.Choice[str]] = []
        if liked and (not needle or needle in "liked songs"):
            out.append(app_commands.Choice(name="Liked songs", value=LIKED))
        for p in lists:
            if needle and needle not in p["name"].lower():
                continue
            tag = "" if p["owner_id"] == uid else " · saved"
            out.append(app_commands.Choice(name=f"{p['name']} · {p['song_count']} songs{tag}"[:100], value=str(p["id"])))
        return out[:25]

    async def any_playlist(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await self._choices(interaction, current, liked=True, owned_only=False)

    async def own_playlist(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await self._choices(interaction, current, liked=False, owned_only=True)

    @app_commands.command(name="view", description="See your playlists, or open one.")
    @app_commands.describe(playlist="A playlist to open (leave empty to see all of them)")
    @app_commands.autocomplete(playlist=any_playlist)
    @command_cooldown(1, 3.0)
    async def view(self, interaction: discord.Interaction, playlist: Optional[str] = None) -> None:
        db = await self._db()
        if not db:
            await self._unavailable(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if playlist == LIKED:
            liked = LikedSongsView(self.bot, interaction.user.id, interaction.guild_id)
            await liked.refresh()
            await interaction.followup.send(view=liked, ephemeral=True)
            return
        if playlist:
            pl = await self._visible(interaction.user.id, playlist)
            if not pl:
                card = create_v2_card_view(title="Playlist Not Found", description="Pick one of your playlists from the list.")
                await interaction.followup.send(view=card, ephemeral=True)
                return
            view = PlaylistView(self.bot, interaction.user.id, int(pl["id"]), interaction.guild_id)
            await interaction.followup.send(view=await view.refresh(), ephemeral=True)
            return
        await interaction.followup.send(view=await PlaylistListView(self.bot, interaction.user.id, interaction.guild_id).refresh(), ephemeral=True)

    @app_commands.command(name="play", description="Play one of your playlists or your liked songs.")
    @app_commands.describe(playlist="The playlist to play", shuffle="Play the songs in random order")
    @app_commands.autocomplete(playlist=any_playlist)
    @command_cooldown(1, 3.0)
    async def play(self, interaction: discord.Interaction, playlist: str, shuffle: bool = False) -> None:
        cog = self._music()
        db = await self._db()
        if not cog or not db:
            await self._unavailable(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if playlist == LIKED:
            rows, label = await db.get_liked_songs(interaction.user.id, 0, 1000), "liked songs"
        else:
            pl = await self._visible(interaction.user.id, playlist)
            if not pl:
                card = create_v2_card_view(title="Playlist Not Found", description="Pick one of your playlists from the list.")
                await interaction.followup.send(view=card, ephemeral=True)
                return
            rows, label = await db.get_playlist_songs(int(pl["id"]), 0, 1000), pl["name"]
        if not rows:
            card = create_v2_card_view(title="Nothing to Play", description=f"**{sanitize_title(label)}** has no songs yet.")
            await interaction.followup.send(view=card, ephemeral=True)
            return
        if shuffle:
            random.shuffle(rows)
        await cog.play_rows(interaction, rows, label)

    @app_commands.command(name="create", description="Make a new empty playlist.")
    @app_commands.describe(name="Name of the playlist")
    @command_cooldown(1, 3.0)
    async def create(self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100]) -> None:
        playlist = await _create_named(interaction, self.bot, name)
        if not playlist:
            return
        view = PlaylistView(self.bot, interaction.user.id, int(playlist["id"]), interaction.guild_id)
        view.notice = "Created. Add songs with the playlist button on the music booth, or from /queue."
        await interaction.response.send_message(view=await view.refresh(), ephemeral=True)

    @app_commands.command(name="import", description="Save a Spotify, YouTube or JioSaavn playlist or album as a playlist.")
    @app_commands.describe(
        link="Link to a Spotify, YouTube (or YouTube Music) or JioSaavn playlist or album",
        name="Name for the new playlist (defaults to the original name)",
        play="Start playing it right away",
    )
    @command_cooldown(1, 15.0)
    async def import_(self, interaction: discord.Interaction, link: str, name: Optional[app_commands.Range[str, 1, 100]] = None,
                      play: bool = False) -> None:
        cog = self._music()
        if not cog:
            await self._unavailable(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await cog.run_import(interaction, link, name, play=play)

    @app_commands.command(name="open", description="Open a playlist someone shared with you by its code.")
    @app_commands.describe(code="The 8-character share code")
    @command_cooldown(1, 3.0)
    async def open_(self, interaction: discord.Interaction, code: app_commands.Range[str, 4, 16]) -> None:
        db = await self._db()
        if not db:
            await self._unavailable(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        pl = await db.get_playlist_by_code(code)
        if not pl:
            card = create_v2_card_view(title="Playlist Not Found", description="No playlist has that code. Check it and try again.")
            await interaction.followup.send(view=card, ephemeral=True)
            return
        view = PlaylistView(self.bot, interaction.user.id, int(pl["id"]), interaction.guild_id)
        await interaction.followup.send(view=await view.refresh(), ephemeral=True)

    @app_commands.command(name="rename", description="Rename one of your playlists.")
    @app_commands.describe(playlist="The playlist to rename", name="Its new name")
    @app_commands.autocomplete(playlist=own_playlist)
    @command_cooldown(1, 3.0)
    async def rename(self, interaction: discord.Interaction, playlist: str, name: app_commands.Range[str, 1, 100]) -> None:
        pl = await self._owned(interaction, playlist)
        if not pl:
            return
        db = await self._db()
        err = await db.rename_playlist(interaction.user.id, int(pl["id"]), name)
        if err == "name_taken":
            card = create_v2_card_view(title="Name Taken", description=f"You already have a playlist called **{sanitize_title(name)}**.")
        elif err:
            card = create_v2_card_view(title="Playlist Not Found", description="Pick one of your playlists from the list.")
        else:
            card = create_v2_card_view(title="Renamed", description=f"**{sanitize_title(pl['name'])}** is now **{sanitize_title(name)}**.")
        await interaction.response.send_message(view=card, ephemeral=True)

    @app_commands.command(name="delete", description="Delete one of your playlists.")
    @app_commands.describe(playlist="The playlist to delete")
    @app_commands.autocomplete(playlist=own_playlist)
    @command_cooldown(1, 3.0)
    async def delete(self, interaction: discord.Interaction, playlist: str) -> None:
        pl = await self._owned(interaction, playlist)
        if not pl:
            return
        view = PlaylistView(self.bot, interaction.user.id, int(pl["id"]), interaction.guild_id)
        await view.refresh()
        await interaction.response.send_message(view=view, ephemeral=True)
        # Reuse the panel's own confirm flow so deleting looks the same everywhere.
        await view._on_delete(interaction)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Playlists(bot))
