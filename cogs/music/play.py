import asyncio
import json
import mimetypes
import os

# import magic
import time
from asyncio.subprocess import Process
from typing import Any
from urllib.parse import parse_qs, urlparse

import discord
import pomice
from discord import ApplicationContext
from discord.commands import Option
from discord.commands.core import SlashCommandGroup
from discord.ext import commands
from discord.interactions import Interaction
from discord.webhook.async_ import WebhookMessage
from pomice.objects import Playlist

from cache import Cache
from .player import Player

AUDIO_EXTS = Cache.AUDIO_EXTS


def _audio_files_in(path: str) -> list[str]:
    """Audio files in the (flat) library, newest first. Hidden files and files without a real audio extension are skipped."""
    if not path or not os.path.isdir(path):
        return []
    files = [
        os.path.join(path, name)
        for name in os.listdir(path)
        if not name.startswith('.') and Cache.is_audio_filename(name)
    ]
    files.sort(key=os.path.getmtime, reverse=True)
    return files


async def _safe_edit(message: Any, *, delete_after: float | None = None, **kwargs) -> None:
    """Edit a status message, tolerating the two known failure modes:

    1. ``WebhookMessage.edit()`` does not accept ``delete_after`` → call without it.
    2. The message may already be gone (deleted or expired) → swallow NotFound.
    """
    try:
        if delete_after is not None and isinstance(message, WebhookMessage):
            await message.edit(**kwargs)
        else:
            await message.edit(delete_after=delete_after, **kwargs) if delete_after is not None else await message.edit(**kwargs)
    except discord.NotFound:
        pass


class Play(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.deleting_files: set[str] = set()
        # self.cache_reload_task.start()

    async def autocomplete_query(self, ctx: discord.AutocompleteContext) -> list[str] | Any:
        start: float = time.perf_counter()

        try:
            query: str = ctx.value.strip()

            if self.bot.cache is None:
                return [query] if query else []

            matches: Any = await self.bot.cache.match(query)

            elapsed: float = (time.perf_counter() - start) * 1000
            self.bot.logger.debug(
                f"Autocomplete {query!r}: {elapsed:.2f} ms"
            )

            # Discord allows at most 25 autocomplete choices,
            # each with a non-empty name of at most 100 characters.
            valid_matches = []
            for match in matches:
                name = match.name if hasattr(match, "name") else str(match)
                if name and name.strip() and len(name) <= 100:
                    valid_matches.append(match)
                if len(valid_matches) == 25:
                    break

            return valid_matches

        except Exception:
            self.bot.logger.exception("Autocomplete failed")
            return [ctx.value] if ctx.value else []

    async def autocomplete_album(self, ctx: discord.AutocompleteContext) -> list[str] | Any:
        """Autocomplete for /play album: cached album names via pg_trgm fuzzy match."""
        try:
            query: str = ctx.value.strip() if ctx.value else ""
            if self.bot.cache is None:
                return []
            matches: Any = await self.bot.cache.album_match(query)
            return matches[:25] if matches else ([query] if query else [])
        except Exception:
            self.bot.logger.exception("Album autocomplete failed")
            return [ctx.value] if ctx.value else []

    play: SlashCommandGroup = discord.SlashCommandGroup(name = 'play', description = 'playing music')

    @staticmethod
    def _normalize_query(query: str) -> str:
        """Turn youtube.com/results?search_query=X URLs into ytsearch: queries Lavalink understands; pass everything else through."""
        if query.startswith(('ytsearch:', 'search:', 'local:', 'http')):
            return query

        parsed = urlparse(query)
        if parsed.scheme in ('http', 'https') and 'youtube.com' in (parsed.netloc or ''):
            path = parsed.path
            if path == '/results':
                q = parse_qs(parsed.query).get('search_query', [''])[0]
                if q:
                    return f'ytsearch:{q}'
            elif path == '/playlist':
                list_id = parse_qs(parsed.query).get('list', [''])[0]
                if list_id:
                    return f'ytsearch:{list_id}'

        return query

    @staticmethod
    def _is_audio_type(mime: str | None, filename: str | None) -> bool:
        """Permissive upload check: Discord often sends no MIME or application/octet-stream, so only clearly non-audio types (text/image) are blocked; Lavalink does the real decode."""
        if not mime:
            mime = mimetypes.guess_type(filename or "")[0]
            if not mime:
                return True

        if mime.split("/", 1)[0].lower() in {"audio", "video"}:
            return True

        if mime.lower() in {"application/octet-stream", "application/binary", "application/unknown"}:
            return True

        return mime.split("/", 1)[0].lower() not in {"text", "image", "message", "multipart", "model"}

    async def join_channel(self, ctx) -> Player | None:
        voice_state = getattr(ctx.author, "voice", None)
        channel = getattr(voice_state, "channel", None)

        if channel is None:
            await ctx.respond(
                "You must be in a voice channel in order for the bot to play music.",
                delete_after=7,
            )
            return None

        try:
            player = await channel.connect(cls=Player)
            await ctx.send(f"Joined the voice channel `{channel}`", delete_after=7)
            return player
        except discord.Forbidden as e:
            self.bot.logger.exception("Voice connect denied (missing permissions)")
            missing: list[str] = []
            if not channel.permissions_for(ctx.guild.me).connect:
                missing.append("Connect")
            if not channel.permissions_for(ctx.guild.me).speak:
                missing.append("Speak")
            hint = f" Missing: {', '.join(missing)}." if missing else ""
            await ctx.respond(
                f"I cannot join that voice channel — missing permission.{hint} "
                f"(Discord error {getattr(e, 'code', '?')})"
            )
            return None
        except Exception:
            self.bot.logger.exception("Failed to connect to voice channel")
            await ctx.respond(
                "Could not connect to the voice channel. Check the bot's permissions."
            )
            return None


    @play.command(
        name='query',
        description='playing a song with a url or a searchterm',
        options=[
            Option(name='query', description='Your url or searchterm', autocomplete=autocomplete_query, required=True),
            Option(name='playlist_from', description='If only, will play from x→x+20', type=int, required=False, default=1),
            Option(name='playlist_to', description='If only will play from 1→x', type=int, required=False, default=None),
        ]
    )
    async def query(
        self,
        ctx: ApplicationContext,
        query: str,
        playlist_from: int,
        playlist_to: int,
    ) -> None:
        await ctx.defer()
        guild_id: int | None = ctx.guild_id
        lock = self.bot.get_player_lock(guild_id)

        player: Player | Any

        async with lock:
            player = self.bot.players.get(guild_id)
            if player is None:
                player = await self.join_channel(ctx)
            if player is None:
                await ctx.respond("Failed to connect to the voice channel.")
                return
            self.bot.players[guild_id] = player

        if not query:
            await ctx.respond('Please use the query handle.')
            return

        # YouTube URLs are downloaded locally via yt-dlp (Lavalink can't reliably
        # stream them here); play the saved file instead of the raw URL.
        is_local_file = False
        if self._is_youtube_url(query):
            status = await ctx.respond('YouTube URL detected — downloading audio…', delete_after=10)
            local_path = await self._download_youtube(query)
            if local_path:
                query = local_path
                is_local_file = True
                await _safe_edit(status, content=f'Downloaded `{os.path.basename(local_path)}` — playing.')
            else:
                await _safe_edit(status, content='Download failed — trying to stream the URL directly.')

        checked_query: Any = await self.bot.cache.check_query(query) if self.bot.cache is not None else query
        checked_query = self._normalize_query(checked_query) if checked_query else ''
        if not checked_query:
            await ctx.respond('Please supply a search term, URL or file.', delete_after=7)
            return

        # If check_query resolved the query to a library file path, mark as local.
        if not is_local_file and self._is_library_path(checked_query):
            is_local_file = True

        results: list[Track] | Playlist | None = await player.get_tracks(query=checked_query)

        if not results:
            await ctx.respond('No results were found for that search term.', delete_after=7,)
            return

        async with lock:
            if isinstance(results, pomice.Playlist):
                tracks_delta: int = (int(playlist_to) - int(playlist_from)) - 1 if playlist_to else 20
                if tracks_delta < 1 or int(playlist_from) < 1 or int(playlist_to) < 1:
                    await ctx.send('Invalid track-range. Will impose the default of first 20 tracks.', delete_after=7,)
                    playlist_from = 1
                    tracks_delta = 20

                i, j = 0, 0
                msg: Interaction | WebhookMessage = await ctx.respond('Adding tracks to the queue.')
                already_added = '\n'
                for track in results.tracks:
                    if j < (int(playlist_from)-1):
                        j += 1
                        continue
                    if i >= tracks_delta:
                        break
                    track.requester = ctx.author
                    player.queue.put(item = track)
                    # self.bot.cache.data_parser(track.title, track.identifier)
                    if not player.is_playing:
                        await player.do_next(bot=self.bot)
                    # progress: str = f'{i+1}/{tracks_delta}'
                    already_added += f' ▸ Added `{track}` to the queue.\n'
                    await _safe_edit(msg, content=f'Added `{i+1}/{tracks_delta}` tracks to the queue. {already_added}')
                    i += 1
                await player.queue_update(qu_ctx = None)
            else:
                track: Track | Any = results[0]
                track.requester = ctx.author
                await ctx.respond(f'Added `{track}` to the queue.', delete_after = 7,)
                player.queue.put(item = track)
                await player.queue_update(qu_ctx = None)
                try:
                    # Learn the artist/album of this track when MusicBrainz can resolve it.
                    # Local library files are owned by the scanner — never re-register them.
                    artist = getattr(track, "author", None)
                    mb_album = await self._mb_album_for(track)
                    if artist and not is_local_file:
                        await self.bot.cache.data_parser(track.title, track.uri or track.identifier, artist=artist, album=mb_album)
                except Exception:
                    self.bot.logger.exception('')
            if not player.is_playing:
                await player.do_next(bot = self.bot)

            await player.embed_send(ctx = ctx, embed_list = player.np_embed_msg, embed = player.npEmbed())

    async def _mb_album_for(self, track) -> str | None:
        """Best-effort: resolve the album a single track belongs to via MusicBrainz.

        Returns the album name, or None when it can't be resolved / no client.
        Kept fire-and-forget style by the caller so a slow lookup never blocks
        the first track from starting.
        """
        if self.bot.mb is None:
            return None
        artist = (getattr(track, "author", "") or "").strip() or None
        title = (getattr(track, "title", "") or "").strip()
        if not title:
            return None
        try:
            resolved = await asyncio.wait_for(self.bot.mb.resolve_album(title, artist_hint=artist), timeout=8)
        except (asyncio.TimeoutError, Exception):
            return None
        return (resolved or {}).get("album") or None

    @staticmethod
    def _is_youtube_url(url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https'):
            return False
        host = (parsed.netloc or '').lower()
        return host in ('youtube.com', 'www.youtube.com', 'm.youtube.com',
                        'music.youtube.com', 'youtu.be', 'www.youtu.be')

    def _is_library_path(self, value: str) -> bool:
        """True when a string is an absolute path inside the configured library (SONG_PATH).

        Used to detect that a resolved track corresponds to a local library file
        (so playback must NOT re-register it in the cache — the scanner owns that).
        """
        lib = self.bot.local_songs_path
        if not lib or not value:
            return False
        try:
            resolved = os.path.realpath(os.path.abspath(value))
            lib_resolved = os.path.realpath(os.path.abspath(lib))
            return resolved.startswith(lib_resolved + os.sep)
        except Exception:
            return False

    async def _download_youtube(self, url: str) -> str | None:
        """Download a YouTube URL via yt-dlp into SONG_PATH; returns the file path.

        Isolated from the Lavalink streaming path so Abistos' setup keeps working:
        plain search terms still stream, YouTube URLs get downloaded instead.
        """
        song_path = self.bot.local_songs_path
        if not song_path:
            return None
        os.makedirs(song_path, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                'yt-dlp', '--dump-json', '--no-playlist', '--no-warnings', url,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                self.bot.logger.info(f'yt-dlp inspect failed for {url}: {stderr.decode(errors="replace")[:200]}')
                return None
            info = json.loads(stdout)
            raw_title = (info.get('title') or 'track').strip()
            safe_title = ''.join(c if c.isalnum() or c in (' ', '-', '.', '_') else '_' for c in raw_title).strip()[:100]
            out_template = os.path.join(song_path, f'{safe_title}.%(ext)s')
            dl = await asyncio.create_subprocess_exec(
                'yt-dlp', '-x', '--audio-format', 'm4a', '--audio-quality', '0',
                '--no-playlist', '--no-warnings',
                '-o', out_template, url,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, dl_err = await dl.communicate()
            if dl.returncode != 0:
                self.bot.logger.info(f'yt-dlp download failed for {url}: {dl_err.decode(errors="replace")[:200]}')
                return None
            # yt-dlp may adjust the final name; find the file it actually wrote.
            prefix = os.path.join(song_path, safe_title)
            for name in sorted(os.listdir(song_path), key=lambda n: os.path.getmtime(os.path.join(song_path, n)), reverse=True):
                full = os.path.join(song_path, name)
                if os.path.isfile(full) and os.path.abspath(full).startswith(prefix) and os.path.getsize(full) > 0:
                    self.bot.logger.info(f'yt-dlp saved {full} for {url}')
                    return full
            return None
        except FileNotFoundError:
            self.bot.logger.info('yt-dlp not found on PATH; YouTube URL streaming skipped.')
            return None
        except Exception:
            self.bot.logger.exception('')
            return None

    async def _play_album(self, ctx, player, query: str, artist_hint: str | None = None) -> None:
        """Play a whole album.

        MusicBrainz supplies the canonical artist + album identity and (when the
        mirror serves it) the ordered track list. Each track is resolved via
        Lavalink/YouTube individually so the user sees every song, numbered and
        grouped under the album header.

        If MusicBrainz returns no track list (common on mirrors that don't
        include recordings), we fall back to a single YouTube search for the
        best match of "artist + album name".

        The resolved artist/album and every queued track are written to the
        artists/albums/album_tracks tables so future searches learn them.
        """
        guild_id: int | None = ctx.guild_id
        lock: Any = self.bot.get_player_lock(guild_id)

        if self.bot.mb is None:
            await ctx.respond('Album resolution is not configured (MusicBrainz unavailable).', delete_after=7)
            return

        status: Interaction | WebhookMessage = await ctx.respond('Resolving album via MusicBrainz…', delete_after=None)

        try:
            resolved = await asyncio.wait_for(
                self.bot.mb.resolve_album(query, artist_hint=artist_hint),
                timeout=40,
            )
        except asyncio.TimeoutError:
            await _safe_edit(status, content='MusicBrainz timed out. Try again, or play the track directly.')
            return

        if not resolved:
            await _safe_edit(status, content=f'Could not resolve `{query}` to an album. Try `artist - album`.')
            return

        artist: str = (resolved.get("artist") or "").strip() or "Unknown artist"
        album: str = (resolved.get("album") or query).strip()
        mb_tracks: list[str] = resolved.get("tracks") or []
        year: str | None = resolved.get("year")

        # Normalize Unicode in artist/album names (MB often uses non-ASCII hyphens
        # like U+2010 or U+2011; ytsearch needs plain ASCII hyphen for best matches).
        artist = artist.replace('\u2010', '-').replace('\u2011', '-')
        album = album.replace('\u2010', '-').replace('\u2011', '-')

        # Persist identity + (best-effort) track list.
        try:
            if mb_tracks:
                await self.bot.cache.store_album(album, artist, [(t, i + 1) for i, t in enumerate(mb_tracks)])
            else:
                await self.bot.cache.data_parser(album, f'mb:{resolved.get("release_id")}', artist=artist, album=album)
        except Exception:
            self.bot.logger.exception('')

        # ---- Queue the resolved track list one by one ----
        if mb_tracks:
            await _safe_edit(status, content=f'Playing **{album}** — {artist}{f" ({year})" if year else ""} • {len(mb_tracks)} tracks')
            added = 0
            failed_tracks: list[str] = []
            for position, title in enumerate(mb_tracks, start=1):
                search = f'ytsearch:{artist} {title}' if artist and artist.lower() != 'unknown artist' else f'ytsearch:{title}'
                try:
                    results: Any = await player.get_tracks(query=search)
                except Exception:
                    self.bot.logger.exception(f'Album {album} track {position} load failed')
                    failed_tracks.append(title)
                    continue
                if not results:
                    self.bot.logger.warning(f'Album {album} track {position} ({title!r}) had no result, skipping')
                    failed_tracks.append(title)
                    continue

                track: Any = results[0]
                track.requester = ctx.author
                track.title = f'{artist} — {title}'
                async with lock:
                    player.queue.put(item=track)
                added += 1

                try:
                    await self.bot.cache.data_parser(track.title, track.uri or track.identifier, artist=artist, album=album)
                except Exception:
                    self.bot.logger.exception('')

                if not player.is_playing and added == 1:
                    async with lock:
                        await player.do_next(bot=self.bot)
                await _safe_edit(status, content=f'Playing **{album}** — {artist} • queued {added}/{len(mb_tracks)}')

            # Fallback: if no individual tracks resolved, try a single album search
            if added == 0 and failed_tracks:
                self.bot.logger.warning(f'Album {album}: all {len(failed_tracks)} individual track searches failed, falling back to album search')
                await _safe_edit(status, content=f'Individual track searches failed for **{album}**, trying album search…')
                try:
                    results: Any = await player.get_tracks(query=f'ytsearch:{artist} {album} full album')
                except Exception:
                    self.bot.logger.exception(f'Album {album} fallback search failed')
                    results = None
                if results:
                    track: Any = results[0]
                    track.requester = ctx.author
                    track.title = f'{artist} — {album} (full album)'
                    async with lock:
                        player.queue.put(item=track)
                    added = 1
                else:
                    await _safe_edit(status, content=f'Could not find **{album}** by {artist} on YouTube. Try `/play query {artist} - {album}`.')
                    return

            async with lock:
                await player.queue_update(qu_ctx=None)
                if not player.is_playing and added:
                    await player.do_next(bot=self.bot)
                await player.embed_send(ctx=ctx, embed_list=player.np_embed_msg, embed=player.npEmbed())
        else:
            # No track list from MusicBrainz (mirror doesn't return recordings).
            # Fallback: search the album as a single YouTube query — user asked
            # for "the album" so we show them what's available.
            try:
                results: Any = await player.get_tracks(
                    query=f'ytsearch:{artist} {album}',
                )
            except Exception:
                self.bot.logger.exception(f'Album {album} fallback search failed')
                results = None

            if not results:
                await _safe_edit(status, content=f'Resolved **{album}** — {artist}, but no tracks were found on YouTube.')
                return

            # Take the first result as the best match for "the album".
            track: Any = results[0]
            track.requester = ctx.author
            track.title = f'{artist} — {album}'
            async with lock:
                player.queue.put(item=track)
            try:
                await self.bot.cache.data_parser(track.title, track.uri or track.identifier, artist=artist, album=album)
            except Exception:
                self.bot.logger.exception('')

            async with lock:
                if not player.is_playing:
                    await player.do_next(bot=self.bot)
                await player.queue_update(qu_ctx=None)
                await player.embed_send(ctx=ctx, embed_list=player.np_embed_msg, embed=player.npEmbed())

    async def _play_local_album(self, ctx, player, album_name: str, track_titles: list[str]) -> None:
        """Queue a locally-known album (from the library scanner / folder structure).

        The titles are file paths or stems the scanner already indexed; each is
        resolved through the normal query pipeline so local files play as files
        and unknown titles fall back to a search.
        """
        guild_id: int | None = ctx.guild_id
        lock: Any = self.bot.get_player_lock(guild_id)

        status: Interaction | WebhookMessage = await ctx.respond(
            f'Playing **{album_name}** — {len(track_titles)} tracks', delete_after=None
        )
        added = 0
        for title in track_titles:
            checked: Any = await self.bot.cache.check_query(title) if self.bot.cache else title
            checked = self._normalize_query(checked) if checked else ''
            if not checked:
                continue
            try:
                results: Any = await player.get_tracks(query=checked)
            except Exception:
                self.bot.logger.exception(f'Local album {album_name} track {title!r} load failed')
                continue
            if not results:
                continue
            track: Any = results[0]
            track.requester = ctx.author
            async with lock:
                player.queue.put(item=track)
            added += 1
            await _safe_edit(status, content=f'Playing **{album_name}** — queued {added}/{len(track_titles)}')
            if not player.is_playing:
                async with lock:
                    await player.do_next(bot=self.bot)

        async with lock:
            await player.queue_update(qu_ctx=None)
            if not player.is_playing and added:
                await player.do_next(bot=self.bot)
            await player.embed_send(ctx=ctx, embed_list=player.np_embed_msg, embed=player.npEmbed())
        if not added:
            await _safe_edit(status, content=f'Album **{album_name}** had no playable tracks.')

    @play.command(
        name='album',
        description='play a whole album — resolves it via MusicBrainz and queues every track',
        options=[
            Option(name='album', description='Album name, or `artist - album`', autocomplete=autocomplete_album, required=True),
        ]
    )
    async def album(self, ctx: ApplicationContext, album: str) -> None:
        await ctx.defer()
        guild_id: int | None = ctx.guild_id
        lock: Any = self.bot.get_player_lock(guild_id)

        async with lock:
            player: Any = self.bot.players.get(guild_id)
            if player is None:
                player = await self.join_channel(ctx)
            if player is None:
                await ctx.respond('Failed to connect to the voice channel.', delete_after=7)
                return
            self.bot.players[guild_id] = player

        # Accept "Artist - Album" as a hint for MusicBrainz resolution.
        artist_hint: str | None = None
        album_query = album
        if ' - ' in album:
            parts = [p.strip() for p in album.split(' - ', 1)]
            if len(parts) == 2:
                artist_hint = parts[0]
                album_query = parts[1]

        # Local library albums (from folder structure / scanner) resolve directly
        # from the DB — no MusicBrainz round-trip needed.
        local_tracks = await self.bot.cache.album_tracks(album_query) if self.bot.cache else []
        if local_tracks:
            await self._play_local_album(ctx, player, album_query, local_tracks)
            return

        await self._play_album(ctx, player, album_query, artist_hint=artist_hint)

    @commands.slash_command(name='songs', description='List the songs in the bot\'s local library.')
    async def songs(self, ctx: ApplicationContext) -> None:
        await ctx.defer()

        songs = _audio_files_in(self.bot.local_songs_path or '')
        if not songs:
            await ctx.respond('The library is empty.', delete_after=7,)
            return

        embed = discord.Embed(
            title=f'Local library ({len(songs)} songs)',
            description='Most recent first. Play one with `/play query <name>`.',
            colour=0x264971,
        )
        for i, f in enumerate(songs[:25], start=1):
            title = os.path.splitext(os.path.basename(f))[0]
            embed.add_field(name=str(i), value=f'`{title}`', inline=False)
        if len(songs) > 25:
            embed.set_footer(text=f'Showing {25} of {len(songs)} — search with `/play query <name>`.')
        await ctx.respond(embed=embed, delete_after=None)

    @commands.slash_command(
        name='backend',
        description='Show or switch the playback backend (lavalink / local). Resets on restart.',
    )
    @discord.option(
        name='mode',
        description='Set the playback backend (leave empty to view the current one)',
        type=str,
        required=False,
        choices=['lavalink', 'local'],
    )
    async def backend(self, ctx: ApplicationContext, mode: str | None = None) -> None:
        await ctx.defer()
        if mode is None:
            await ctx.respond(
                f"Playback backend: **{self.bot.backend}**. "
                "Switch with `/backend mode:lavalink` or `/backend mode:local`.",
                delete_after=15,
            )
            return
        if mode == self.bot.backend:
            await ctx.respond(f'Backend is already **{mode}**.', delete_after=7)
            return
        self.bot.backend = mode
        self.bot.logger.info(self.bot.format(f'Playback backend switched to {mode} (runtime).', mode=2))
        await ctx.respond(f'Playback backend set to **{mode}** until restart.', delete_after=7)

    @play.command(
        name='attachment',
        description='playing a song with you uploading an attachment',)
    @discord.option(
        name='attachment',
        description='Upload a file to play',
        type=discord.Attachment,
        required=True,)
    @discord.option(
        name='song_name',
        description='If not supplied. Song will not be saved.',
        type=str,
        required=False,)
    async def attachment(
        self,
        ctx: ApplicationContext,
        attachment: discord.Attachment,
        song_name: str | None = None,
    ) -> None:
        self.bot.logger.info(
            f'ATTACHMENT DEBUG: user={ctx.author.id}, '
            f'owner={await self.bot.is_owner(ctx.author)}, '
            f'guild={ctx.guild_id}, '
            f'attachment={attachment.filename}'
        )
        await ctx.defer()
        guild_id: int | None = ctx.guild_id
        lock: Any = self.bot.get_player_lock(guild_id)

        async with lock:
            player: Any = self.bot.players.get(guild_id)
            if player is None:
                player = await self.join_channel(ctx)
            if player is None:
                await ctx.respond("Failed to connect to the voice channel.")
                return
            self.bot.players[guild_id] = player

        if attachment:
            # A given song_name earns a permanent spot in the library; without one the file
            # goes to /tmp, plays, and is deleted after the track ends (deleting_files).
            if song_name:
                if not self.bot.local_songs_path:
                    await ctx.respond('The bot has no configured song path (SONG_PATH).', delete_after=7,)
                    return
                os.makedirs(name = self.bot.local_songs_path, exist_ok = True)
                # Never let a user-chosen song_name escape the library directory or
                # masquerade as a different file type (path separators, '..', no extension).
                song_name = os.path.basename(song_name.strip())
                if not song_name or song_name.startswith('.') or not Cache.is_audio_filename(song_name):
                    await ctx.respond(
                        f'Invalid song name `{song_name}` — it must be a plain file name ending in an audio extension (e.g. `{os.path.splitext(attachment.filename or "song")[0]}.mp3`).',
                        delete_after=10,
                    )
                    return
                file_name = song_name
            else:
                os.makedirs('/tmp', exist_ok=True)
                base: str = os.path.splitext(attachment.filename or 'song')[0]
                file_name = f'song_{int(time.time())}_{base[-40:]}'

            file_path = os.path.join(
                self.bot.local_songs_path if song_name else '/tmp',
                file_name,
            )
            thumbnail_file_path: str = f'{file_path}.png'

            # mime_type = self.magic.from_buffer(await attachment.read())
            mime_type: str | None = attachment.content_type or mimetypes.guess_type(attachment.filename or "")[0]
            if not self._is_audio_type(mime_type, attachment.filename):
                await ctx.respond(f'Unsupported file type: {mime_type}', delete_after=7,)
                return

            await attachment.save(fp = file_path)  # pyright: ignore[reportArgumentType]
            self.bot.logger.info(self.bot.format(f'Saved upload to {file_path}'))

            if not os.path.isfile(path = thumbnail_file_path):
                try:
                    process: Process = await asyncio.create_subprocess_exec(
                        "ffmpeg",
                        "-i", file_path,
                        "-y",                       # overwrite any stale thumbnail
                        "-an",                      # drop audio, keep the picture
                        "-vframes", "1",             # exactly one frame
                        thumbnail_file_path,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    returncode: int = await process.wait()
                    if returncode != 0:
                        self.bot.logger.info("Could not extract thumbnail.")
                except Exception:
                    self.bot.logger.info('Could not extract thumbnail.')

            results: Any = await player.get_tracks(query=file_path)
            if not results:
                await ctx.respond("Could not load that audio file.", delete_after=7,)
                return
            track: Any = results[0]
            track.requester = ctx.author
            track.identifier = file_path
            track.title = file_name
            track.uri = 'local'

            async with lock:
                await ctx.respond(f'Added `{track}` to the queue.', delete_after=7,)
                player.queue.put(track)
                await player.queue_update(qu_ctx=None)

            if song_name:
                try:
                    await self.bot.cache.data_parser(track.title, track.identifier)
                except Exception:
                    self.bot.logger.exception('')
            else:
                self.deleting_files.add(track.identifier)

        async with lock:
            if not player.is_playing:
                await player.do_next(bot=self.bot)

            await player.embed_send(ctx=ctx, embed_list=player.np_embed_msg, embed=player.npEmbed())


    def _purge_local_file(self, track) -> None:
        """Delete an unnamed uploaded file from disk once its track is done."""
        if track.identifier not in self.deleting_files:
            return
        try:
            os.remove(track.identifier)
            self.bot.logger.info(
                self.bot.format(f'Deleted {track.identifier} since song_name not set.')
            )
        except OSError:
            self.bot.logger.exception('')
        finally:
            self.deleting_files.discard(track.identifier)

    @commands.Cog.listener()
    async def on_pomice_track_end(self, player: Player, track, _) -> None:
        self._purge_local_file(track)
        try:
            if player.progress:
                player.progress.stop()
            await player.do_next(bot = self.bot)
            await player.queue_update(qu_ctx = None)
        except discord.errors.HTTPException as e:
            if e.status == 401 and e.code == 50027:
                await player.queue_update(qu_ctx = None)
            else:
                raise

    @commands.Cog.listener()
    async def on_pomice_track_stuck(self, player: Player, track, _) -> None:
        self._purge_local_file(track)
        if player.progress:
            player.progress.stop()
        await player.do_next(bot=self.bot)
        await player.queue_update(qu_ctx=None)

    @commands.Cog.listener()
    async def on_pomice_track_exception(self, player: Player, track, _) -> None:
        self._purge_local_file(track)
        if player.progress:
            player.progress.stop()
        await player.do_next(bot=self.bot)
        await player.queue_update(qu_ctx=None)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after) -> None:
        if member.id != self.bot.user.id:
            return

        # Bot disconnected from a voice channel
        if before.channel is not None and after.channel is None:
            for player in self.bot.players.values():
                if player.progress:
                    player.progress.stop()

                await player.embed_delete()

            self.bot.logger.info(
                self.bot.format('The bot has been disconnected from the voice channel.')
            )

            # Check whether there is still a voice client in the channel
            current_channels: list[Any] = [
                vc for vc in self.bot.voice_clients
                if vc.channel.id == before.channel.id
            ]

            if current_channels:
                self.bot.logger.info(
                    self.bot.format('Bot is still in another channel, no action needed.')
                )
                return

            # No longer connected to that channel, tear down its Player
            guild_id: Any = member.guild.id
            player: Any = self.bot.players.get(guild_id)

            if player is not None:
                await player.teardown()

                if player.is_dead:
                    self.bot.players.pop(guild_id, None)

            voice_client: Any | None = discord.utils.get(
                iterable = self.bot.voice_clients,
                guild=member.guild,
            )

            if voice_client is not None:
                await voice_client.disconnect()

    @commands.Cog.listener()
    async def on_message(self, message) -> None:
        if message.author.bot:
            return

        if message:
            return

    # @tasks.loop(seconds=10)
    # async def cache_reload_task(self):
    #     self.bot.cache.reload_cache()

def setup(bot) -> None:
    bot.add_cog(Play(bot))

    @commands.slash_command(
        name='remove_mb_albums',
        description='Remove all MusicBrainz-imported albums from the database.',
    )
    async def remove_mb_albums(self, ctx: ApplicationContext) -> None:
        """Remove albums that came from MusicBrainz, preserving local pseudo-albums."""
        await ctx.defer()
        try:
            async with self.bot.db.acquire() as conn:
                # Count MB albums first
                rows = await conn.fetch(
                    "SELECT name, artist_id FROM albums WHERE source = 'musicbrainz'"
                )
                count = len(rows)
                
                if count == 0:
                    await ctx.respond('No MusicBrainz-imported albums found.', delete_after=10)
                    return
                
                # Delete from album_tracks first (foreign key constraint)
                await conn.execute(
                    """
                    DELETE FROM album_tracks
                    WHERE album_name IN (SELECT name FROM albums WHERE source = 'musicbrainz')
                    """
                )
                
                # Delete from albums
                await conn.execute("DELETE FROM albums WHERE source = 'musicbrainz'")
            
            self.bot.logger.info(
                self.bot.format(f'Removed {count} MusicBrainz-imported albums.', mode=2)
            )
            await ctx.respond(
                f'Removed {count} MusicBrainz-imported albums. Local pseudo-albums preserved.',
                delete_after=15,
            )
        except Exception as e:
            self.bot.logger.exception('Failed to remove MB albums')
            await ctx.respond(f'Error: {e}', delete_after=15)
