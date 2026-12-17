import asyncio
import logging
import os
import textwrap
from asyncio.locks import Lock
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString

import aiohttp
import asyncpg
import discord
from asyncpg.pool import Pool
from rich.logging import RichHandler
from rich.panel import Panel
from watchfiles import awatch, Change

from album_group import group_by_artist, group_by_artist_album, parse_library
from cache import Cache
from cogs.music.player import Player
from musicbrainz import MusicBrainz

FORMAT = '%(message)s'
logging.basicConfig(
    level = 'INFO',
    format = FORMAT,
    datefmt = '[%X]',
    handlers = [RichHandler(rich_tracebacks = True, markup = True)],
    force = True
)

class BotClass(discord.Bot):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        self.current_activity: str | LiteralString | None = None
        self.track_title: str | None = None
        self.farmers = []
        self.servers = {}
        self.players: dict[int, Player] = {}
        self.player_locks: dict[int, asyncio.Lock] = {}

        self.logger = logging.getLogger(__name__)

        self.db: Pool | None = None
        self.cache: Cache | None = None
        # NOTE: do NOT name this self.http — discord.Client reserves self.http
        # for its internal HTTPClient (used by login()/API calls). Colliding
        # here breaks bot.login with "'NoneType' object has no attribute 'static_login'".
        self.aiohttp_session: aiohttp.ClientSession | None = None
        self.mb = None

        self.node = None
        self.backend: str = 'lavalink'  # 'lavalink' | 'local' — centralized playback backend (Task 7)
        self.public_ip: str | None = None
        self.local_songs_path: str | None = None

        self.song_watcher_task: asyncio.Task | None = None

        logging.getLogger(name = 'discord.gateway').setLevel(logging.CRITICAL)
        logging.getLogger(name = 'discord.client').setLevel(logging.CRITICAL)

    async def _connect_to_db(self):
        """Build the Postgres connection and return a live pool.

        The devenv Postgres service exposes a Unix socket (robust: it works
        without a fixed TCP port) and listens on 127.0.0.1:5432. We prefer the
        socket directory when it is available and fall back to TCP, trying 5432
        first and 5433 second for compatibility. asyncpg treats a *directory*
        ``host`` as a Unix-socket directory, so this needs no extra flag.
        """
        user = os.getenv("DB_USER", "discordBot")
        database = os.getenv("DB_NAME", "discordQuery")
        base_kwargs = dict(
            user=user,
            database=database,
            min_size=1,
            max_size=10,
            command_timeout=10.0,
        )

        # Prefer a Unix socket: it needs no fixed TCP port and works for
        # both the local devenv service and a remote one. The devenv service
        # puts its socket in a hash directory, so discover it if we don't
        # already know it.
        socket_dir = os.getenv("DB_SOCKET")
        if not socket_dir:
            for base in (
                f"/run/user/{os.getuid()}",
                "/run/user/0",
            ):
                if os.path.isdir(base):
                    for entry in sorted(os.listdir(base)):
                        candidate = os.path.join(base, entry, "postgres")
                        if os.path.isdir(candidate) and os.path.exists(
                            os.path.join(candidate, ".s.PGSQL.5432")
                        ):
                            socket_dir = candidate
                            break
                if socket_dir:
                    break

        candidates: list[dict[str, object]] = []
        if socket_dir and os.path.isdir(socket_dir):
            candidates.append({**base_kwargs, "host": socket_dir})
        host = os.getenv("DB_HOST", "localhost")
        port = os.getenv("DB_PORT", "5432")
        if not str(port).isdigit() or int(port) <= 0:
            port = "5432"
        candidates.append({**base_kwargs, "host": host, "port": int(port)})
        if int(port) != 5432:
            candidates.append({**base_kwargs, "host": host, "port": 5432})

        attempts: list[str] = []
        last_error: BaseException | None = None
        for candidate in candidates:
            is_socket = "port" not in candidate
            target = str(candidate["host"]) if is_socket else f"{candidate['host']}:{candidate['port']}"
            try:
                pool = await asyncpg.create_pool(**candidate)
                async with pool.acquire() as conn:
                    await conn.fetchval("SELECT 1")  # prove the pool actually connects
                attempts.append(f"connected to {target}")
                return pool
            except Exception as exc:  # noqa: BLE001 - collect every candidate's failure for a clear message
                attempts.append(f"{target} failed: {exc.__class__.__name__}: {exc}")
                last_error = exc
                try:
                    await pool.close()
                except Exception:
                    pass

        detail = "; ".join(attempts) if attempts else "no connection targets configured"
        raise RuntimeError(
            "Could not connect to PostgreSQL (discordBot/discordQuery). "
            f"{detail}. "
            "Check that the devenv Postgres service is running and that "
            "DB_SOCKET / DB_HOST / DB_PORT point at it."
        ) from last_error

    async def initialize(self):
        await self._ensure_library_dir()
        self.db = await self._connect_to_db()
        self.logger.info(msg = "PostgreSQL Database pool created")
        async with self.db.acquire() as conn:
            for ddl in (Cache.SCHEMA_PG_TRGM, Cache.SCHEMA, Cache.SCHEMA_ALBUM, Cache.SCHEMA_ALBUM_TRACK):
                await conn.execute(ddl.strip())

        self.aiohttp_session = aiohttp.ClientSession()
        self.mb = MusicBrainz(self.aiohttp_session, self.logger)
        self.cache = Cache(self.db, self.logger, musicbrainz=self.mb)
        self.logger.info(msg = "Cache initialized")
        # inspect(self.cache)

    async def _ensure_library_dir(self) -> None:
        """Make sure the local song library (SONG_PATH) exists before the first sync."""
        if self.local_songs_path:
            os.makedirs(self.local_songs_path, exist_ok=True)

    def _library_files(self, recursive: bool = False) -> list[Path]:
        """All audio files in the library, newest first.

        With ``recursive=True`` files from subfolders are included too, so the
        scanner can use folder structure as artist/album metadata (Task 4).
        """
        path = Path(self.local_songs_path) if self.local_songs_path else None
        if not path or not path.is_dir():
            return []
        files = [
            entry for entry in (path.rglob('*') if recursive else path.iterdir())
            if entry.is_file() and not any(p.startswith('.') for p in entry.relative_to(path).parts) and Cache.is_audio_filename(entry.name) and not Cache.is_temp_file(entry.name)
        ]
        files.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
        return files

    @staticmethod
    def _track_title_for(file_path: Path) -> str:
        """Human title for a library file: the filename without its extension."""
        return file_path.stem

    async def _upsert_library_file(self, file_path: Path) -> None:
        """Insert one library file into the tracks table, or bump its weight if already known."""
        async with self.db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO tracks (id, title, weight)
                VALUES ($1, $2, $3)
                ON CONFLICT (id) DO UPDATE SET
                    weight = tracks.weight + 1
                """,
                str(file_path),
                self._track_title_for(file_path),
                20,
            )

    async def sync_library(self) -> int:
        """Insert every library file into the tracks table. Existing rows only get their weight bumped, so repeated syncs stay idempotent."""
        files = self._library_files()
        if self.db is None or not files:
            return 0

        for index, file_path in enumerate(files, start=1):
            try:
                await self._upsert_library_file(file_path)
                self.logger.debug(f"Library sync {index}/{len(files)}: {file_path.name}")
            except Exception:
                self.logger.exception(f"Failed to sync library file {file_path.name}")

        self.logger.info(
            self.format(f'{len(files)} songs in the local library are tracked.', mode=2)
        )
        return len(files)

    async def sync_album_groups(self) -> dict[str, list[str]]:
        """Group the local library into albums and persist the groupings.

        Folder structure wins (``<root>/<Artist>/<Album>/track.mp3`` gives
        artist=Artist, album=Album — Task 4 pseudo albums). Files without a
        usable folder layout fall back to filename/tag artist clustering.
        Returns {(artist, album|None): [titles]}.
        """
        if self.db is None:
            return {}

        root = Path(self.local_songs_path) if self.local_songs_path else None
        files = self._library_files(recursive=True)
        if not files:
            return {}

        entries = parse_library(files, root=root)
        groups = group_by_artist_album(entries)
        result: dict[str, list[str]] = {}

        for (artist, album), members in groups.items():
            if len(members) < 2:
                continue  # a single file is not an "album group"
            titles = [m.title or m.stem for m in members]
            result[f'{artist} - {album}' if album else artist] = titles
            try:
                await self._persist_album_group(artist, titles, album=album)
            except Exception:
                self.logger.exception(f'Failed to persist album group {artist}')

        self.logger.info(
            self.format(f'{len(result)} album groups learned from the local library.', mode=2)
        )
        return result

    async def _persist_album_group(self, artist: str, titles: list[str], album: str | None = None) -> None:
        """Write one artist's library tracks into albums/album_tracks (idempotent).

        ``album`` is the folder-derived album name when the library uses an
        ``Artist/Album/track.mp3`` layout; otherwise a generic local-library
        album name is used.
        """
        if self.db is None or not titles:
            return
        album_name = album if album else f'{artist} — Local Library'
        async with self.db.acquire() as conn:
            await conn.execute(
                "INSERT INTO artists (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
                artist,
            )
            await conn.execute(
                "INSERT INTO albums (name, artist_id) VALUES ($1, $2) ON CONFLICT (name, artist_id) DO NOTHING",
                album_name,
                artist,
            )
            # Link each track so /play album can list them (was missing: album row
            # existed but album_tracks was empty → nothing to display).
            rows = [(t, album_name, artist, pos) for pos, t in enumerate(titles, start=1)]
            await conn.executemany(
                """
                INSERT INTO album_tracks (track_id, album_name, album_artist_id, position)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (track_id, album_name, album_artist_id, position) DO NOTHING
                """,
                rows,
            )

    async def _watch_library(self) -> None:
        """Watch the song library at runtime and add new files to the database. Deletions are ignored on purpose: a missing file simply fails to load when played."""
        folder = self.local_songs_path
        if not folder or not os.path.isdir(folder):
            self.logger.warning("No SONG_PATH set or missing — library watcher idle.")
            return

        self.logger.info(self.format(f'Watching {folder} for new songs...'))
        try:
            async for changes in awatch(folder, step=500, debounce=1000, stop_event=asyncio.Event()):
                added: list[str] = []
                for change, filename in changes:
                    if change not in (Change.added, Change.modified):
                        continue
                    file_path = Path(folder) / filename
                    if not file_path.is_file() or file_path.name.startswith('.') or not Cache.is_audio_filename(file_path.name) or Cache.is_temp_file(file_path.name):
                        continue
                    try:
                        await self._upsert_library_file(file_path)
                        added.append(filename)
                    except Exception:
                        self.logger.exception(f"Watcher failed to add {filename}")
                if added:
                    self.logger.info(self.format(f'New song(s) added to the database: {", ".join(added)}', mode=2))
        except asyncio.CancelledError:
            self.logger.info("Library watcher stopped.")
            raise

    async def start_library_sync(self) -> None:
        """Startup sync of SONG_PATH into the database, then start the runtime watcher. Called from on_ready / on_resumed."""
        if self.song_watcher_task is not None:
            return  # already started

        if self.db is None:
            self.logger.error("Library sync skipped: database pool is not initialized.")
            return

        self._library_scanning = True
        self.logger.info(self.format('Starting background library scan...', mode=2))
        
        try:
            await self._ensure_library_dir()
            # Run scan in background task so bot can handle commands immediately
            asyncio.create_task(self._background_sync(), name="library-sync")
        except Exception:
            self._library_scanning = False
            self.logger.exception("Startup library sync failed.")

        self.song_watcher_task = asyncio.create_task(self._watch_library(), name="library-watcher")

    async def _background_sync(self) -> None:
        """Background task for initial library scan."""
        try:
            await self.sync_library()
            await self.sync_album_groups()
        except Exception:
            self.logger.exception("Background library sync failed.")
        finally:
            self._library_scanning = False
            self.logger.info(self.format('Library scan complete.', mode=2))

    async def stop_library_sync(self) -> None:
        if self.song_watcher_task is not None:
            self.song_watcher_task.cancel()
            try:
                await self.song_watcher_task
            except (asyncio.CancelledError, Exception):
                pass
            self.song_watcher_task = None

    def get_player_lock(self, guild_id: int) -> asyncio.Lock:
        lock: Lock | None = self.player_locks.get(guild_id)

        if lock is None:
            lock = asyncio.Lock()
            self.player_locks[guild_id] = lock

        return lock

    def cleanup_logs(self, logs_dir) -> None:
        now: datetime = datetime.now()
        for filename in os.listdir(logs_dir):
            file_path: Any = os.path.join(logs_dir, filename)
            if os.path.isfile(path = file_path):
                file_mod_time: datetime = datetime.fromtimestamp(timestamp = os.path.getmtime(file_path))
                if now - file_mod_time > timedelta(days=10):
                    os.remove(path = file_path)
                    print(f'Deleted old log file: {filename}')

    def log_error(self, error_message) -> None:
        logs_dir: str = os.path.join(os.getcwd(), 'logs')
        if not os.path.exists(path = logs_dir):
            os.makedirs(name = logs_dir)

        today: str = datetime.now().strftime(format = '%d.%m.%Y')
        log_filename: str = f'error_{today}.log'
        log_filepath: str = os.path.join(logs_dir, log_filename)

        with open(file = log_filepath, mode = 'a') as log_file:
            log_line = f'[{datetime.now().strftime(format = "%H:%M:%S")}] - {error_message}'.rstrip('\n')
            log_file.write(log_line + '\n')

        self.cleanup_logs(logs_dir)

    async def status_light(self, mode) -> None:
        if mode == 1:
            for _ in range(3):
                await asyncio.create_subprocess_shell('echo 1 > /sys/class/leds/auxiliary/brightness')
                await asyncio.sleep(1)
                await asyncio.create_subprocess_shell('echo 0 > /sys/class/leds/auxiliary/brightness')
                await asyncio.sleep(1)
        if mode == 2:
            await asyncio.create_subprocess_shell('echo 1 > /sys/class/leds/working/brightness')
            await asyncio.sleep(1)
            await asyncio.create_subprocess_shell('echo 0 > /sys/class/leds/working/brightness')

    def format(self, text='', title='', mode=0, uri='') -> str:
        if mode == 0: # plain text with possible title
            return f'{title}[yellow]{text}[/yellow]'
        elif mode == 1: # error
            self.log_error(error_message = str(text))
            # asyncio.create_task(self.status_light(mode))
            return f'[red]{title}[/red]{text}'
        elif mode == 2: # success
            #asyncio.create_task(self.status_light(mode))
            return f'[green]{title}[/green]{text}'
        elif mode == 3:
            hypertext: str = f'[link={uri}]{text}[/link]'
            return f'{title}[yellow]{hypertext}[/yellow]'
        else:
            return ''

    async def presence(self, track_title='NO_CHANGE') -> None:
        if track_title != 'NO_CHANGE':
            self.track_title = track_title

        status_strings: list[Any] = []
        for identifier, server in self.servers.items():
            if not server:
                continue
            try:
                status: Any = await server.get_status()
            except Exception:
                continue
            if status and getattr(status, "players", None) and getattr(status.players, "online", None) is not None:
                status_strings.append(f"{identifier}: {status.players.online}")

        joined_statuses: LiteralString = ', '.join(status_strings)
        new_activity: str | LiteralString | None
        if self.track_title and joined_statuses:
            new_activity = f"{self.track_title} - {joined_statuses}"
        elif self.track_title:
            new_activity = f"{self.track_title}"
        else:
            new_activity = joined_statuses  # may be "" if no statuses

        if new_activity != self.current_activity:
            self.current_activity = new_activity
            if not self.current_activity:
                await self.change_presence(activity=None)
            else:
                await self.change_presence(activity=discord.Activity(
                    type=discord.ActivityType.playing,
                    name=self.current_activity))


    def filtered_cogs(self, mode) -> None:
        for foldername, subfolders, filenames in os.walk(top = 'cogs'):
            for filename in filenames:
                if filename.endswith('.py') and filename not in [
                    'errorHandler.py',
                    'player.py',
                    'cache.py',
                    'mojang_api.py',
                    'emoji.py'
                ]:
                    self.logger.info(msg = self.format(text = filename, title = f'Trying to {mode} '))
                    extension: str = os.path.join(foldername, filename).replace('.py', '').replace('/', '.')
                    try:
                        if mode == 'load':
                            self.load_extension(name = extension)
                        elif mode == 'unload':
                            self.unload_extension(name = extension)
                        else:
                            self.logger.error(msg = self.format(text = 'Incorrect mode parsed.'))
                            return
                        self.logger.info(msg = self.format(text = extension, title = f'Successfully {mode}ed extension: ', mode = 2))
                    except Exception:
                        self.logger.exception(msg = '')
        print()

    def updateTimes(self) -> None:
        for farmer in self.farmers:
            farmer.stopTimer()
            # t.sleep(2)
            farmer.startTimer()

    def stopTimes(self) -> None:
        for farmer in self.farmers:
            print(f'{[farmer.name for farmer in self.farmers]}')
            farmer.stopTimer()
            # Farmers.remove(farmer)

    def helptext(self) -> Panel | None:
        mappings: list[list[str]] = [["DEBUG", "green"], ["INFO", "blue"], ["WARNING", "red"]]
        logLevel: str | None = None
        for mapping in mappings:
            if str(logging.getLevelName(self.logger.level)) == mapping[0]:
                logLevel = (f"[{mapping[1]}]{mapping[0]}[/{mapping[1]}]")
        if not logLevel:
            logLevel = (f"[bright_black]{logging.getLevelName(self.logger.level)}[/bright_black]")

        if logLevel:
            message: str = textwrap.dedent(text = rf'''
                [medium_violet_red]q[/medium_violet_red] = Quit
                [medium_violet_red]r[/medium_violet_red] = soft restart
                [medium_violet_red]R[/medium_violet_red] = Hard restart

                [medium_violet_red]i[/medium_violet_red] = Set logger to [blue]INFO[/blue]                            >> \[logger: [blue]{logLevel}[/blue]]
                [medium_violet_red]d[/medium_violet_red] = Set logger to [green]DEBUG[/green]                           >>
                [medium_violet_red]w[/medium_violet_red] = Set logger to [red]WARNING[/red]                         >>
                [medium_violet_red]c[/medium_violet_red] = cache<toggle> (Don't/append changes to cache) >> \[cache: {'[green]active[/green]' if self.cache and self.cache.cache_isactive else '[red]inactive[/red]'}]
            ''')

            return Panel(renderable = f'{message}', title = 'Help', border_style = 'medium_violet_red', expand = True, subtitle = 'Help', highlight = True)
