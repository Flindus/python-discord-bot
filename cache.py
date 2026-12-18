import time


class Cache:
    # Shared with the library scanner (BotClass) and the /play commands.
    AUDIO_EXTS = ('.mp3', '.m4a', '.flac', '.ogg', '.opus', '.wav', '.aac', '.aiff', '.wma', '.webm', '.mka', '.oga')
    # Suffixes yt-dlp and similar downloaders leave on in-progress files.
    TEMP_SUFFIXES = ('.part', '.ytdl', '.temp', '.tmp', '.f140', '.f139', '.f141', '.f248', '.f249', '.f250', '.f251', '.webm.part', '.mp3.part', '.m4a.part', '.flac.part')

    @staticmethod
    def is_audio_filename(name: str) -> bool:
        """True when a filename carries a real audio extension.

        Files without an audio extension (e.g. 'Self Care- Honey Morello')
        are skipped by the library scanner, watcher and /songs listing so
        they cannot leak into autocomplete as ghost tracks.
        """
        return name.lower().endswith(Cache.AUDIO_EXTS)

    @staticmethod
    def is_temp_file(name: str) -> bool:
        """True for in-progress download files that must never be indexed."""
        lowered = name.lower()
        return lowered.endswith(Cache.TEMP_SUFFIXES)

    # The two tables this layer owns. Kept here so a single source of truth
    # documents the whole schema for the music bot.
    SCHEMA_PG_TRGM = """
        CREATE EXTENSION IF NOT EXISTS pg_trgm
    """
    SCHEMA = """
        CREATE TABLE IF NOT EXISTS artists(
            name TEXT PRIMARY KEY
        )
    """
    SCHEMA_ALBUM = """
        CREATE TABLE IF NOT EXISTS albums(
            name TEXT,
            artist_id TEXT REFERENCES artists(name),
            PRIMARY KEY (name, artist_id)
        )
    """
    SCHEMA_ALBUM_TRACK = """
        CREATE TABLE IF NOT EXISTS album_tracks(
            track_id TEXT,
            album_name TEXT,
            album_artist_id TEXT,
            position INTEGER,
            PRIMARY KEY (track_id, album_name, album_artist_id, position),
            FOREIGN KEY (album_name, album_artist_id) REFERENCES albums(name, artist_id)
        )
    """

    def __init__(self, db, logger, musicbrainz=None):
        self.db = db
        self.logger = logger
        # MusicBrainz client (optional; used to learn artist/album for a query).
        self.mb = musicbrainz
        # self.data = {}
        # self.sorted_titles_cache = None
        # self.url_pattern = re.compile(r'^https:\/\/[^\s]+$')
        self.cache_isactive: bool = True
        # self.reload_cache()
        # self.conn = psycopg2.connect(**config())
        # self.cur = self.conn.cursor()

    async def match(self, query: str):
        start = time.perf_counter()

        async with self.db.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT title
                FROM tracks
                WHERE title ILIKE $1
                ORDER BY weight DESC
                LIMIT 25
                """,
                f"%{query}%",
            )

        elapsed = (time.perf_counter() - start) * 1000
        self.logger.info(
            f"Cache query {query!r}: {elapsed:.2f} ms, {len(rows)} results"
        )
        return [row["title"] for row in rows]

    async def album_match(self, query: str) -> list[str]:
        """Fuzzy-match a free-text query against cached album names (pg_trgm similarity)."""
        try:
            async with self.db.acquire() as conn:
                if not query or not query.strip():
                    rows = await conn.fetch(
                        """
                        SELECT name, artist_id
                        FROM albums
                        ORDER BY name
                        LIMIT 20
                        """
                    )
                else:
                    rows = await conn.fetch(
                        """
                        SELECT name, artist_id, similarity(name, $1) AS sim
                        FROM albums
                        WHERE similarity(name, $1) > 0.15
                           OR artist_id ILIKE '%' || $1 || '%'
                        ORDER BY sim DESC
                        LIMIT 25
                        """,
                        query.strip(),
                    )
            return [f"{row['artist_id']} - {row['name']}" if row["artist_id"] else row["name"] for row in rows]
        except Exception:
            self.logger.exception("Failed to match album query %r", query)
            return []

    async def album_tracks(self, query: str) -> list[str]:
        """Resolve a free-text album query to its track titles, in position order.

        Matches against cached album names (pg_trgm). When the album has
        album_tracks rows, returns the ordered titles so ``/play album`` can
        queue them individually instead of falling back to one search.

        Local-library albums win ties and near-ties over MusicBrainz-resolved
        rows: the scanner indexes real files the user owns, while MB rows are
        title-only. Without this preference, pg_trgm similarity hands MB the
        win (e.g. exact name match 1.000 vs "— Local Library" suffix 0.435).
        """
        if not query or not query.strip():
            return []
        try:
            async with self.db.acquire() as conn:
                album = await conn.fetchrow(
                    """
                    SELECT name, artist_id, similarity(name, $1) AS sim
                    FROM albums
                    WHERE similarity(name, $1) > 0.3
                    ORDER BY (name LIKE '%— Local Library') DESC, sim DESC
                    LIMIT 1
                    """,
                    query.strip(),
                )
                if not album:
                    return []
                rows = await conn.fetch(
                    """
                    SELECT track_id FROM album_tracks
                    WHERE album_name = $1 AND album_artist_id = $2
                    ORDER BY position
                    """,
                    album['name'],
                    album['artist_id'],
                )
            return [row['track_id'] for row in rows]
        except Exception:
            self.logger.exception("Failed to fetch album tracks for %r", query)
            return []

    async def check_query(self, query: str) -> str | None:
        """Map a free-text query to a cached track id.

        Returns the cached id when a title matches closely, otherwise the raw
        query (so it can be searched live). Returns None only when the query
        is blank after stripping.
        """
        if not query or not query.strip():
            return None
        query = query.strip()
        try:
            async with self.db.acquire() as conn:
                result = await conn.fetchrow(
                    """
                    SELECT id
                    FROM tracks
                    WHERE similarity(title, $1) > 0.8
                    LIMIT 1
                    """,
                    query,
                )

            if result:
                identifier = result["id"]
                self.logger.debug(
                    f"Found track for {query}: {identifier}"
                )
                return identifier

            self.logger.debug(
                f"Did not find any identifier, searching for: {query}"
            )
            return query

        except Exception:
            self.logger.exception(
                f"Failed to check query: {query}"
            )
            return query


    async def data_parser(self, title: str, identifier: str, artist: str | None = None, album: str | None = None) -> None:
        """Record a played track, bumping its weight, and — when we know them —
        link it to its artist and album.

        ``artist`` / ``album`` are optional so the existing two-arg call sites
        (local file, attachment) keep working unchanged. When supplied they are
        upserted into ``artists`` / ``albums`` and the track is appended to
        ``album_tracks`` (deduplicated by PK).
        """
        if not self.cache_isactive:
            return

        try:
            async with self.db.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO tracks (id, title, weight)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (id)
                    DO UPDATE SET
                        weight = tracks.weight + 1
                    """,
                    identifier,
                    title,
                    20,
                )

                if artist and album:
                    await conn.execute(
                        "INSERT INTO artists (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
                        artist,
                    )
                    await conn.execute(
                        "INSERT INTO albums (name, artist_id) VALUES ($1, $2) ON CONFLICT (name, artist_id) DO NOTHING",
                        album,
                        artist,
                    )
                    # Position is unknown for a single track we just played; use 0
                    # so it does not collide with a full-album import that starts at 1.
                    await conn.execute(
                        """
                        INSERT INTO album_tracks (track_id, album_name, album_artist_id, position)
                        VALUES ($1, $2, $3, 0)
                        ON CONFLICT (track_id, album_name, album_artist_id, position) DO NOTHING
                        """,
                        identifier,
                        album,
                        artist,
                    )

        except Exception:
            self.logger.exception(
                "Failed to update track cache for %s (%s)",
                title,
                identifier,
            )

    async def store_album(
        self,
        album: str,
        artist: str,
        tracks: list[tuple[str, int]],
    ) -> int:
        """Persist a full album: artist, album row, and every (track_title, position) pair.

        ``tracks`` is a list of (track_title, position) in album order. Returns the
        number of track rows linked (0 on failure / inactive cache).
        """
        if not self.cache_isactive:
            return 0

        if not (album and artist and tracks):
            return 0

        try:
            async with self.db.acquire() as conn:
                await conn.execute(
                    "INSERT INTO artists (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
                    artist,
                )
                await conn.execute(
                    "INSERT INTO albums (name, artist_id) VALUES ($1, $2) ON CONFLICT (name, artist_id) DO NOTHING",
                    album,
                    artist,
                )

                # Use a single multi-row INSERT ... ON CONFLICT DO NOTHING for speed.
                rows = [(t, album, artist, pos) for (t, pos) in tracks]
                await conn.executemany(
                    """
                    INSERT INTO album_tracks (track_id, album_name, album_artist_id, position)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (track_id, album_name, album_artist_id, position) DO NOTHING
                    """,
                    rows,
                )
                return len(rows)

        except Exception:
            self.logger.exception("Failed to store album %s by %s", album, artist)
            return 0
