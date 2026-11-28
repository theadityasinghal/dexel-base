"""Saved playlists, play history and the add-to-playlist picker (Components V2).

All panels here are private (ephemeral) and belong to the member who opened them. Playing goes
through Music.play_rows, which handles the voice checks, joining and the booth.
"""

from __future__ import annotations

import logging
import math
import random
from typing import Any, Awaitable, Callable, Dict, List, Optional

import discord
from discord.ext import commands

from cogs.music.music_ui import LIKED_LIMIT, Track, format_duration, sanitize_title
from utils.icons import THUMBS
from utils.ui import (
    ModernModal,
    ModernV2LayoutView,
    back_button,
    confirm_in_place,
    create_v2_card_view,
    empty_hint,
    format_card_header,
    icon_button,
    module_header,
)

logger = logging.getLogger("dexel.music.playlists")

MODULE = "music"
PAGE = 10
SOURCE_NAMES = {"spotify": "Spotify", "youtube": "YouTube", "jiosaavn": "JioSaavn"}


def _music(bot: commands.Bot) -> Any:
    return bot.get_cog("Music")


async def _db(bot: commands.Bot) -> Any:
    cog = _music(bot)
    return await cog._get_db() if cog else None


def track_row(playable: Any) -> Dict[str, Any]:
    """A playing/queued wavelink track as a playlist row."""
    track = Track.from_playable(playable)
    return {
        "track_key": str(getattr(playable, "identifier", "") or track.uri),
        "title": str(getattr(playable, "title", "") or track.title),
        "author": str(getattr(playable, "author", "") or track.author),
        "uri": track.uri or "",
        "artwork": track.artwork,
        "duration_seconds": track.duration,
    }


def song_lines(rows: List[Dict[str, Any]], start: int, guild_id: Optional[int]) -> str:
    lines = []
    for i, r in enumerate(rows, start=start + 1):
        title = sanitize_title(r["title"], guild_id)
        author = sanitize_title(r["author"], guild_id)
        dur = format_duration(int(r.get("duration_seconds") or 0))
        lines.append(f"`{i}.` [{title}]({r['uri']}) · {author} · {dur}" if r.get("uri") else f"`{i}.` {title} · {author} · {dur}")
    return "\n".join(lines)[:3900]


def added_text(name: str, result: Any, max_songs: int) -> str:
    """Notice after adding songs: 'Added 3 songs to Chill.' plus duplicates and the size limit."""
    if result is None:
        return "That playlist is gone or isn't yours."
    added, dupes, over = result
    more = ""
    if added == 0 and over:
        return f"**{name}** is full ({max_songs:,} songs).{more}"
    if added == 0:
        return f"Already in **{name}**."
    parts = [f"Added {added} song{'s' if added != 1 else ''} to **{name}**."]
    if dupes:
        parts.append(f"{dupes} {'was' if dupes == 1 else 'were'} already there.")
    if over:
        parts.append(f"{over} didn't fit ({max_songs:,} max).{more}")
    return " ".join(parts)


async def unique_name(db: Any, owner_id: int, name: str) -> str:
    """`name`, or `name (2)`, `name (3)`... if the owner already has one called that."""
    taken = {p["name"].lower() for p in await db.list_playlists(owner_id)}
    base = name.strip()[:90] or "Playlist"
    if base.lower() not in taken:
        return base
    n = 2
    while f"{base} ({n})".lower() in taken:
        n += 1
    return f"{base} ({n})"


class NameModal(ModernModal):
    """One text field for a playlist name."""

    def __init__(self, title: str, on_done: Callable[[discord.Interaction, str], Awaitable[None]], default: str = "") -> None:
        super().__init__(title=title)
        self.on_done = on_done
        self.name = discord.ui.TextInput(label="Playlist name", default=default[:100] or None, min_length=1, max_length=100)
        self.add_item(self.name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_done(interaction, self.name.value.strip())


class ImportModal(ModernModal, title="Import a Playlist"):
    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot
        self.link = discord.ui.TextInput(
            label="Spotify, YouTube or JioSaavn link",
            placeholder="https://open.spotify.com/playlist/...",
            max_length=300,
        )
        self.name = discord.ui.TextInput(label="Name (optional)", required=False, max_length=100)
        self.add_item(self.link)
        self.add_item(self.name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog = _music(self.bot)
        await interaction.response.defer(ephemeral=True, thinking=True)
        if cog:
            await cog.run_import(interaction, self.link.value, self.name.value or None, play=False)


async def _create_named(interaction: discord.Interaction, bot: commands.Bot, name: str) -> Optional[Dict[str, Any]]:
    """Creates a playlist for the clicker, answering with an error card if it can't. Not deferred."""
    db = await _db(bot)
    if not db:
        await interaction.response.send_message(view=create_v2_card_view(title="Playlists Unavailable", description="Try again later."), ephemeral=True)
        return None
    playlist, err = await db.create_playlist(interaction.user.id, name)
    if err == "limit":
        max_lists, _ = db.playlist_limits()
        await interaction.response.send_message(view=create_v2_card_view(
            title="Playlist Limit Reached", description=f"You have {max_lists} playlists, the most allowed."), ephemeral=True)
        return None
    if err == "name_taken":
        await interaction.response.send_message(view=create_v2_card_view(
            title="Name Taken", description=f"You already have a playlist called **{name[:100]}**."), ephemeral=True)
        return None
    return playlist


# ---------------------------------------------------------------------------------------------
# Add to playlist
# ---------------------------------------------------------------------------------------------

class AddToPlaylistView(ModernV2LayoutView):
    """Pick one of your playlists (or make a new one) to add songs to."""

    def __init__(self, bot: commands.Bot, user_id: int, rows: List[Dict[str, Any]], what: str, guild_id: Optional[int] = None) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.user_id = user_id
        self.rows = [r for r in rows if r.get("track_key")]
        self.what = what
        self.guild_id = guild_id
        self.playlists: List[Dict[str, Any]] = []
        self.max_songs = 200

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def refresh(self) -> "AddToPlaylistView":
        db = await _db(self.bot)
        if db:
            self.playlists = await db.list_playlists(self.user_id)
            _, self.max_songs = db.playlist_limits()
        self.build()
        return self

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        status = f"**{self.what}**\nPick a playlist, or make a new one." if self.playlists else f"**{self.what}**\nYou have no playlists yet. Make one to add this."
        container.add_item(module_header("Add to Playlist", MODULE, status))
        container.add_item(discord.ui.Separator(visible=True))
        if self.playlists:
            select = discord.ui.Select(placeholder="Choose a playlist", min_values=1, max_values=1)
            for p in self.playlists[:25]:
                select.add_option(label=p["name"][:100], value=str(p["id"]), description=f"{p['song_count']} songs"[:100])
            select.callback = self._on_pick
            container.add_item(discord.ui.ActionRow(select))
        notice = self.take_notice()
        if notice:
            container.add_item(notice)
        container.add_item(discord.ui.ActionRow(icon_button("New playlist", "listplus", discord.ButtonStyle.primary, self._on_new)))
        self.add_item(container)

    async def _add(self, playlist_id: int, name: str) -> str:
        db = await _db(self.bot)
        if not db:
            return "Playlists can't be saved right now. Try again later."
        result = await db.add_playlist_songs(self.user_id, playlist_id, self.rows)
        return added_text(name, result, self.max_songs)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        pl = next((p for p in self.playlists if str(p["id"]) == (values[0] if values else "")), None)
        if not pl:
            await interaction.response.defer()
            return
        await interaction.response.defer()
        self.notice = await self._add(int(pl["id"]), pl["name"])
        await self.refresh()
        await interaction.edit_original_response(view=self)

    async def _on_new(self, interaction: discord.Interaction) -> None:
        async def done(modal_inter: discord.Interaction, name: str) -> None:
            playlist = await _create_named(modal_inter, self.bot, name)
            if not playlist:
                return
            await modal_inter.response.defer()
            self.notice = await self._add(int(playlist["id"]), playlist["name"])
            await self.refresh()
            await modal_inter.edit_original_response(view=self)

        await interaction.response.send_modal(NameModal("New Playlist", done))


# ---------------------------------------------------------------------------------------------
# One song: play, add, like, remove
# ---------------------------------------------------------------------------------------------

class SongActionView(ModernV2LayoutView):
    """Actions for one song picked from a list."""

    def __init__(self, bot: commands.Bot, user_id: int, guild_id: Optional[int], row: Dict[str, Any],
                 on_remove: Optional[Callable[[discord.Interaction], Awaitable[None]]] = None) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.user_id = user_id
        self.guild_id = guild_id
        self.row = row
        self.on_remove = on_remove
        self.build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        title = sanitize_title(self.row["title"], self.guild_id)
        sub = sanitize_title(self.row["author"], self.guild_id)
        art = self.row.get("artwork")
        text = discord.ui.TextDisplay(f"{format_card_header(title)}\n{sub}")
        container.add_item(discord.ui.Section(text, accessory=discord.ui.Thumbnail(art)) if art else text)
        notice = self.take_notice()
        if notice:
            container.add_item(notice)
        row = discord.ui.ActionRow()
        row.add_item(icon_button("Play", "play", discord.ButtonStyle.primary, self._on_play))
        row.add_item(icon_button("Add to playlist", "listplus", discord.ButtonStyle.secondary, self._on_add))
        row.add_item(icon_button("Like", "love", discord.ButtonStyle.danger, self._on_like))
        if self.on_remove:
            row.add_item(icon_button("Remove", "trash", discord.ButtonStyle.danger, self.on_remove))
        container.add_item(row)
        self.add_item(container)

    async def _on_play(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        cog = _music(self.bot)
        if cog:
            await cog.play_rows(interaction, [self.row], sanitize_title(self.row["title"], self.guild_id))

    async def _on_add(self, interaction: discord.Interaction) -> None:
        view = AddToPlaylistView(self.bot, self.user_id, [self.row], sanitize_title(self.row["title"], self.guild_id), self.guild_id)
        await interaction.response.send_message(view=await view.refresh(), ephemeral=True)

    async def _on_like(self, interaction: discord.Interaction) -> None:
        db = await _db(self.bot)
        if not db:
            await interaction.response.defer()
            return
        r = self.row
        liked, count = await db.toggle_liked_song(
            self.user_id, track_key=r["track_key"], title=r["title"][:300], author=r["author"][:300],
            uri=r.get("uri") or "", artwork=r.get("artwork"), duration_seconds=int(r.get("duration_seconds") or 0),
        )
        if liked is None:
            self.notice = f"Your liked songs are full ({count}/{LIKED_LIMIT})."
        else:
            self.notice = f"Added to your liked songs ({count}/{LIKED_LIMIT})." if liked else "Removed from your liked songs."
        self.build()
        await interaction.response.edit_message(view=self)


# ---------------------------------------------------------------------------------------------
# One playlist
# ---------------------------------------------------------------------------------------------

class PlaylistView(ModernV2LayoutView):
    """A playlist's songs. The owner can share, rename, delete and remove songs; others can save it."""

    def __init__(self, bot: commands.Bot, viewer_id: int, playlist_id: int, guild_id: Optional[int],
                 parent: Optional["PlaylistListView"] = None) -> None:
        super().__init__(timeout=900)
        self.bot = bot
        self.viewer_id = viewer_id
        self.playlist_id = playlist_id
        self.guild_id = guild_id
        self.parent = parent
        self.page = 0
        self.playlist: Optional[Dict[str, Any]] = None
        self.rows: List[Dict[str, Any]] = []
        self.saved = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.viewer_id

    @property
    def is_owner(self) -> bool:
        return bool(self.playlist and self.playlist["owner_id"] == self.viewer_id)

    async def refresh(self) -> "PlaylistView":
        db = await _db(self.bot)
        self.playlist = await db.get_playlist(self.playlist_id) if db else None
        if self.playlist:
            total = int(self.playlist["song_count"])
            pages = max(1, math.ceil(total / PAGE))
            self.page = max(0, min(self.page, pages - 1))
            self.rows = await db.get_playlist_songs(self.playlist_id, self.page * PAGE, PAGE) if total else []
            if not self.is_owner:
                self.saved = await db.is_playlist_saved(self.viewer_id, self.playlist_id)
        self.build()
        return self

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        pl = self.playlist
        if not pl:
            container.add_item(module_header("Playlist Not Found", MODULE, "**This playlist was deleted.**"))
            if self.parent:
                container.add_item(discord.ui.ActionRow(back_button(self._on_back)))
            self.add_item(container)
            return

        total = int(pl["song_count"])
        status = f"**{total} song{'s' if total != 1 else ''} · {format_duration(int(pl['total_seconds'] or 0))}.**"
        if not self.is_owner:
            status += f" Made by <@{pl['owner_id']}>."
        source = SOURCE_NAMES.get(pl.get("source") or "")
        subtitle = f"Imported from {source}" if source else None
        art = next((r.get("artwork") for r in self.rows if r.get("artwork")), None)
        container.add_item(module_header(pl["name"], MODULE, status, subtitle=subtitle, thumbnail_url=art or THUMBS[MODULE]))
        container.add_item(discord.ui.Separator(visible=True))

        if self.rows:
            container.add_item(discord.ui.TextDisplay(song_lines(self.rows, self.page * PAGE, self.guild_id)))
            select = discord.ui.Select(placeholder="Pick a song", min_values=1, max_values=1)
            for i, r in enumerate(self.rows):
                select.add_option(label=sanitize_title(r["title"], self.guild_id)[:100], value=str(i),
                                  description=sanitize_title(r["author"], self.guild_id)[:100])
            select.callback = self._on_pick
            container.add_item(discord.ui.ActionRow(select))
        else:
            hint = "Add songs with the playlist button on the music booth, or from /queue." if self.is_owner else "This playlist is empty."
            container.add_item(discord.ui.TextDisplay(empty_hint(hint)))

        notice = self.take_notice()
        if notice:
            container.add_item(notice)
        container.add_item(discord.ui.Separator(visible=True))

        pages = max(1, math.ceil(total / PAGE))
        row = discord.ui.ActionRow()
        row.add_item(icon_button(None, "prev", discord.ButtonStyle.secondary, self._on_prev, disabled=self.page == 0))
        row.add_item(icon_button(None, "forward", discord.ButtonStyle.secondary, self._on_next, disabled=self.page >= pages - 1))
        row.add_item(icon_button("Play", "play", discord.ButtonStyle.primary, self._on_play, disabled=total == 0))
        row.add_item(icon_button("Shuffle", "shuffle", discord.ButtonStyle.secondary, self._on_shuffle, disabled=total < 2))
        if self.is_owner:
            row.add_item(icon_button("Share", "link", discord.ButtonStyle.secondary, self._on_share))
        else:
            row.add_item(icon_button("Saved" if self.saved else "Save", "love",
                                     discord.ButtonStyle.danger if self.saved else discord.ButtonStyle.secondary, self._on_save))
        container.add_item(row)

        row2 = discord.ui.ActionRow()
        if self.parent:
            row2.add_item(back_button(self._on_back))
        if self.is_owner:
            row2.add_item(icon_button("Rename", "edit", discord.ButtonStyle.secondary, self._on_rename))
            row2.add_item(icon_button("Delete", "trash", discord.ButtonStyle.danger, self._on_delete))
        if row2.children:
            container.add_item(row2)
        container.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1}/{pages}"))
        self.add_item(container)

    async def _redraw(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()
        await self.refresh()
        await interaction.edit_original_response(view=self)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        self.page -= 1
        await self._redraw(interaction)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        await self._redraw(interaction)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        if not self.parent:
            await interaction.response.defer()
            return
        await interaction.response.defer()
        await self.parent.refresh()
        await interaction.edit_original_response(view=self.parent)

    async def _all_rows(self) -> List[Dict[str, Any]]:
        db = await _db(self.bot)
        return await db.get_playlist_songs(self.playlist_id, 0, 1000) if db else []

    async def _play(self, interaction: discord.Interaction, shuffle: bool) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self._all_rows()
        if shuffle:
            random.shuffle(rows)
        cog = _music(self.bot)
        if cog and rows and self.playlist:
            await cog.play_rows(interaction, rows, self.playlist["name"])

    async def _on_play(self, interaction: discord.Interaction) -> None:
        await self._play(interaction, shuffle=False)

    async def _on_shuffle(self, interaction: discord.Interaction) -> None:
        await self._play(interaction, shuffle=True)

    async def _on_share(self, interaction: discord.Interaction) -> None:
        code = self.playlist["share_code"] if self.playlist else ""
        self.notice = f"Share code **{code}**. Anyone can open it with `/playlist open code:{code}`."
        self.build()
        await interaction.response.edit_message(view=self)

    async def _on_save(self, interaction: discord.Interaction) -> None:
        db = await _db(self.bot)
        if not db:
            await interaction.response.defer()
            return
        saved = await db.toggle_saved_playlist(self.viewer_id, self.playlist_id)
        if saved is None:
            self.notice = f"You've saved {db.SAVED_PLAYLISTS_LIMIT} playlists, the most allowed."
        else:
            self.notice = "Saved to your playlists." if saved else "Removed from your playlists."
        await self._redraw(interaction)

    async def _on_rename(self, interaction: discord.Interaction) -> None:
        async def done(modal_inter: discord.Interaction, name: str) -> None:
            db = await _db(self.bot)
            err = await db.rename_playlist(self.viewer_id, self.playlist_id, name) if db else "not_found"
            self.notice = {None: "Renamed.", "name_taken": f"You already have a playlist called **{name[:100]}**."}.get(err, "Couldn't rename it.")
            await modal_inter.response.defer()
            await self.refresh()
            await modal_inter.edit_original_response(view=self)

        await interaction.response.send_modal(NameModal("Rename Playlist", done, default=self.playlist["name"] if self.playlist else ""))

    async def _on_delete(self, interaction: discord.Interaction) -> None:
        name = self.playlist["name"] if self.playlist else "this playlist"
        ok = await confirm_in_place(interaction, f"**{name}** and its songs will be deleted. People who saved it lose it too.",
                                    confirm_label="Delete playlist", title="Delete this playlist?")
        if ok:
            db = await _db(self.bot)
            if db:
                await db.delete_playlist(self.viewer_id, self.playlist_id)
            if self.parent:
                self.parent.notice = f"Deleted **{name}**."
                await self.parent.refresh()
                await interaction.edit_original_response(view=self.parent)
                return
            await interaction.edit_original_response(view=create_v2_card_view(title="Playlist Deleted", description=f"Deleted **{name}**."))
            return
        await self.refresh()
        await interaction.edit_original_response(view=self)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values or int(values[0]) >= len(self.rows):
            await interaction.response.defer()
            return
        row = self.rows[int(values[0])]
        on_remove = None
        if self.is_owner:
            async def on_remove(remove_inter: discord.Interaction) -> None:
                db = await _db(self.bot)
                removed = await db.remove_playlist_song(self.viewer_id, self.playlist_id, row["track_key"]) if db else False
                msg = f"Removed from **{self.playlist['name']}**." if removed else "It was already removed."
                await remove_inter.response.edit_message(view=create_v2_card_view(title="Removed" if removed else "Not Found", description=msg))
        view = SongActionView(self.bot, self.viewer_id, self.guild_id, row, on_remove=on_remove)
        await interaction.response.send_message(view=view, ephemeral=True)


# ---------------------------------------------------------------------------------------------
# All your playlists
# ---------------------------------------------------------------------------------------------

class PlaylistListView(ModernV2LayoutView):
    """Your playlists and the ones you saved, plus Liked songs."""

    def __init__(self, bot: commands.Bot, user_id: int, guild_id: Optional[int]) -> None:
        super().__init__(timeout=900)
        self.bot = bot
        self.user_id = user_id
        self.guild_id = guild_id
        self.mine: List[Dict[str, Any]] = []
        self.saved: List[Dict[str, Any]] = []
        self.liked = 0
        self.limits = (10, 200)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def refresh(self) -> "PlaylistListView":
        db = await _db(self.bot)
        if db:
            self.mine = await db.list_playlists(self.user_id)
            self.saved = await db.list_saved_playlists(self.user_id)
            self.liked = await db.count_liked_songs(self.user_id)
            self.limits = db.playlist_limits()
        self.build()
        return self

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        max_lists, max_songs = self.limits
        status = (f"**{len(self.mine)} of {max_lists} playlists.** Pick one to open it."
                  if self.mine or self.saved else "**No playlists yet.** Make one, or import one from Spotify, YouTube or JioSaavn.")
        container.add_item(module_header("Your Playlists", MODULE, status, subtitle=f"Up to {max_songs} songs each"))
        container.add_item(discord.ui.Separator(visible=True))

        def line(i: int, p: Dict[str, Any], by: bool = False) -> str:
            extra = f" · by <@{p['owner_id']}>" if by else ""
            return f"`{i}.` **{sanitize_title(p['name'], self.guild_id)}** · {p['song_count']} songs · {format_duration(int(p['total_seconds'] or 0))}{extra}"

        blocks = []
        if self.mine:
            blocks.append("\n".join(line(i, p) for i, p in enumerate(self.mine, 1)))
        if self.saved:
            blocks.append("**Saved**\n" + "\n".join(line(i, p, by=True) for i, p in enumerate(self.saved, 1)))
        if blocks:
            container.add_item(discord.ui.TextDisplay("\n\n".join(blocks)[:3900]))

        select = discord.ui.Select(placeholder="Open a playlist", min_values=1, max_values=1)
        select.add_option(label="Liked songs", value="liked", description=f"{self.liked} songs")
        for p in (self.mine + self.saved)[:24]:
            mine = p["owner_id"] == self.user_id
            select.add_option(label=p["name"][:100], value=str(p["id"]),
                              description=(f"{p['song_count']} songs" + ("" if mine else " · saved"))[:100])
        select.callback = self._on_pick
        container.add_item(discord.ui.ActionRow(select))

        notice = self.take_notice()
        if notice:
            container.add_item(notice)
        row = discord.ui.ActionRow()
        row.add_item(icon_button("New playlist", "listplus", discord.ButtonStyle.primary, self._on_new))
        row.add_item(icon_button("Import", "link", discord.ButtonStyle.secondary, self._on_import))
        container.add_item(row)
        self.add_item(container)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            await interaction.response.defer()
            return
        await interaction.response.defer()
        if values[0] == "liked":
            from cogs.music.music_ui import LikedSongsView

            liked = LikedSongsView(self.bot, self.user_id, self.guild_id)
            await liked.refresh()
            await interaction.followup.send(view=liked, ephemeral=True)
            return
        view = PlaylistView(self.bot, self.user_id, int(values[0]), self.guild_id, parent=self)
        await interaction.edit_original_response(view=await view.refresh())

    async def _on_new(self, interaction: discord.Interaction) -> None:
        async def done(modal_inter: discord.Interaction, name: str) -> None:
            playlist = await _create_named(modal_inter, self.bot, name)
            if not playlist:
                return
            await modal_inter.response.defer()
            view = PlaylistView(self.bot, self.user_id, int(playlist["id"]), self.guild_id, parent=self)
            view.notice = "Created. Add songs from the music booth or /queue."
            await modal_inter.edit_original_response(view=await view.refresh())

        await interaction.response.send_modal(NameModal("New Playlist", done))

    async def _on_import(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ImportModal(self.bot))


# ---------------------------------------------------------------------------------------------
# Import result
# ---------------------------------------------------------------------------------------------

class ImportResultView(ModernV2LayoutView):
    """Shown after an import: play it, open it, or see which songs weren't found."""

    def __init__(self, bot: commands.Bot, user_id: int, guild_id: Optional[int], playlist: Dict[str, Any],
                 summary: str, missed: List[str]) -> None:
        super().__init__(timeout=900)
        self.bot = bot
        self.user_id = user_id
        self.guild_id = guild_id
        self.playlist = playlist
        self.summary = summary
        self.missed = missed
        self.build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        container.add_item(module_header(f"Imported {self.playlist['name']}", MODULE, self.summary))
        row = discord.ui.ActionRow()
        row.add_item(icon_button("Play", "play", discord.ButtonStyle.primary, self._on_play))
        row.add_item(icon_button("Open", "list", discord.ButtonStyle.secondary, self._on_open))
        if self.missed:
            row.add_item(icon_button(f"Not found ({len(self.missed)})", "search", discord.ButtonStyle.secondary, self._on_missed))
        container.add_item(row)
        self.add_item(container)

    async def _on_play(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        db = await _db(self.bot)
        rows = await db.get_playlist_songs(int(self.playlist["id"]), 0, 1000) if db else []
        cog = _music(self.bot)
        if cog and rows:
            await cog.play_rows(interaction, rows, self.playlist["name"])

    async def _on_open(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        view = PlaylistView(self.bot, self.user_id, int(self.playlist["id"]), self.guild_id)
        await interaction.followup.send(view=await view.refresh(), ephemeral=True)

    async def _on_missed(self, interaction: discord.Interaction) -> None:
        shown = self.missed[:40]
        more = f"\n-# And {len(self.missed) - len(shown)} more." if len(self.missed) > len(shown) else ""
        text = "\n".join(f"- {discord.utils.escape_markdown(m)[:120]}" for m in shown) + more
        card = create_v2_card_view(title="Not Found on JioSaavn", description=text[:3900])
        await interaction.response.send_message(view=card, ephemeral=True)


# ---------------------------------------------------------------------------------------------
# Server play history
# ---------------------------------------------------------------------------------------------

class HistoryView(ModernV2LayoutView):
    """Recently played songs in this server."""

    def __init__(self, bot: commands.Bot, user_id: int, guild_id: int, rows: List[Dict[str, Any]]) -> None:
        super().__init__(timeout=900)
        self.bot = bot
        self.user_id = user_id
        self.guild_id = guild_id
        self.all_rows = rows
        self.page = 0
        self.build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    def build(self) -> None:
        self.clear_items()
        container = discord.ui.Container()
        total = len(self.all_rows)
        status = f"**The last {total} songs played here.** Pick one to play, save or like it." if total else "**Nothing played here yet.**"
        container.add_item(module_header("Recently Played", MODULE, status))
        container.add_item(discord.ui.Separator(visible=True))
        if not total:
            container.add_item(discord.ui.TextDisplay(empty_hint("Songs show up here once they play.")))
            self.add_item(container)
            return

        pages = max(1, math.ceil(total / PAGE))
        self.page = max(0, min(self.page, pages - 1))
        rows = self.all_rows[self.page * PAGE:(self.page + 1) * PAGE]
        lines = []
        for i, r in enumerate(rows, start=self.page * PAGE + 1):
            title = sanitize_title(r["title"], self.guild_id)
            when = f" · <t:{int(r['played_at'].timestamp())}:R>" if r.get("played_at") else ""
            lines.append(f"`{i}.` [{title}]({r['uri']}) · {sanitize_title(r['author'], self.guild_id)}{when}")
        container.add_item(discord.ui.TextDisplay("\n".join(lines)[:3900]))
        select = discord.ui.Select(placeholder="Pick a song", min_values=1, max_values=1)
        for i, r in enumerate(rows):
            select.add_option(label=sanitize_title(r["title"], self.guild_id)[:100], value=str(self.page * PAGE + i),
                              description=sanitize_title(r["author"], self.guild_id)[:100])
        select.callback = self._on_pick
        container.add_item(discord.ui.ActionRow(select))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        row.add_item(icon_button(None, "prev", discord.ButtonStyle.secondary, self._on_prev, disabled=self.page == 0))
        row.add_item(icon_button(None, "forward", discord.ButtonStyle.secondary, self._on_next, disabled=self.page >= pages - 1))
        row.add_item(icon_button("Play all", "play", discord.ButtonStyle.primary, self._on_play_all))
        row.add_item(icon_button("Save as playlist", "listplus", discord.ButtonStyle.secondary, self._on_save_all))
        container.add_item(row)
        container.add_item(discord.ui.TextDisplay(f"-# Page {self.page + 1}/{pages}"))
        self.add_item(container)

    def _unique_rows(self) -> List[Dict[str, Any]]:
        seen, out = set(), []
        for r in self.all_rows:
            if r["track_key"] not in seen:
                seen.add(r["track_key"])
                out.append(r)
        return out

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        self.page -= 1
        self.build()
        await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        self.build()
        await interaction.response.edit_message(view=self)

    async def _on_play_all(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        cog = _music(self.bot)
        if cog:
            await cog.play_rows(interaction, list(reversed(self._unique_rows())), "recently played songs")

    async def _on_save_all(self, interaction: discord.Interaction) -> None:
        rows = self._unique_rows()
        view = AddToPlaylistView(self.bot, self.user_id, rows, f"{len(rows)} recently played songs", self.guild_id)
        await interaction.response.send_message(view=await view.refresh(), ephemeral=True)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values or int(values[0]) >= len(self.all_rows):
            await interaction.response.defer()
            return
        view = SongActionView(self.bot, self.user_id, self.guild_id, self.all_rows[int(values[0])])
        await interaction.response.send_message(view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
