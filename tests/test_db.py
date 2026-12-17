"""DB integration tests for the track cache (pg_trgm fuzzy matching).

Skipped entirely when no PostgreSQL is reachable — the tests must never
require the user's real database or credentials. When a DB is available the
suite creates a throwaway database (``discordQuery_test``) and drops it after.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import asyncpg
except ImportError:
    asyncpg = None

from cache import Cache


def _db_dsn() -> str | None:
    """Return a DSN for a throwaway test database, or None when unavailable."""
    if asyncpg is None:
        return None
    user = os.getenv("DB_USER", "discordBot")
    database = os.getenv("DB_NAME", "discordQuery")
    host = os.getenv("DB_HOST", "localhost")
    port = os.getenv("DB_PORT", "5432")
    # Point at a disposable database; never touch the real one.
    test_db = f"{database}_test"
    dsn = f"postgresql://{user}@{host}:{port}/{test_db}"
    return dsn


@pytest.fixture()
def db_pool():
    """Create (or recreate) the disposable test database and return a pool."""
    dsn = _db_dsn()
    if dsn is None:
        pytest.skip("asyncpg unavailable")

    async def setup() -> tuple[object, object]:
        # Connect to the maintenance database first so we can create the test db.
        admin = await asyncpg.connect(
            user=os.getenv("DB_USER", "discordBot"),
            host=os.getenv("DB_HOST", "localhost"),
            port=int(os.getenv("DB_PORT", "5432")),
            database=os.getenv("DB_NAME", "discordQuery"),
        )
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{os.getenv("DB_NAME", "discordQuery")}_test"')
            await admin.execute(f'CREATE DATABASE "{os.getenv("DB_NAME", "discordQuery")}_test"')
        finally:
            await admin.close()
        pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=2)
        return pool, pool

    loop = asyncio.new_event_loop()
    try:
        pool, _ = loop.run_until_complete(setup())
    except Exception:
        loop.close()
        pytest.skip("no PostgreSQL reachable for tests")
    yield pool
    loop.run_until_complete(pool.close())
    loop.close()


def test_pg_trgm_extension(db_pool):
    async def check():
        async with db_pool.acquire() as conn:
            row = await conn.fetchval(
                "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'"
            )
        assert row == 1

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(check())


def test_similarity_function(db_pool):
    async def check():
        async with db_pool.acquire() as conn:
            val = await conn.fetchval("SELECT similarity('hello', 'helo')")
        assert val > 0

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(check())


def test_schema_tables_created(db_pool):
    async def check():
        async with db_pool.acquire() as conn:
            for ddl in (Cache.SCHEMA, Cache.SCHEMA_ALBUM, Cache.SCHEMA_ALBUM_TRACK):
                await conn.execute(ddl)
            tables = await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
        names = {r["table_name"] for r in tables}
        assert "artists" in names
        assert "albums" in names
        assert "album_tracks" in names

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(check())


def test_album_tracks_prefers_local_library_over_musicbrainz(db_pool):
    """Regression for the open issue 'Album fuzzy match prefers MB over local library'.

    pg_trgm similarity gives an exact MB title a 1.000 score, while the local
    scanner's '<artist> — Local Library' naming sits far lower (e.g. 0.435).
    album_tracks() must still return the LOCAL album's track list, because the
    local library is the source of truth for files the user actually owns.
    """

    async def check():
        async with db_pool.acquire() as conn:
            for ddl in (Cache.SCHEMA, Cache.SCHEMA_ALBUM, Cache.SCHEMA_ALBUM_TRACK):
                await conn.execute(ddl)
            await conn.execute("DELETE FROM album_tracks")
            await conn.execute("DELETE FROM albums")
            # MB-resolved row: bare title, scores 1.000 against the query.
            await conn.execute(
                "INSERT INTO albums (name, artist_id) VALUES ($1, $2)",
                "Imminence", "Bjarm",
            )
            # Scanner row: real local files, lower raw similarity.
            await conn.execute(
                "INSERT INTO albums (name, artist_id) VALUES ($1, $2)",
                "imminence — Local Library", "imminence",
            )
            for pos in (1, 2, 3):
                await conn.execute(
                    "INSERT INTO album_tracks (track_id, album_name, album_artist_id, position) "
                    "VALUES ($1, $2, $3, $4)",
                    f"/home/luftiy/Musik/track{pos}.mp3",
                    "imminence — Local Library", "imminence", pos,
                )

        logger = type("L", (), {"exception": staticmethod(lambda *a, **k: None),
                                 "debug": staticmethod(lambda *a, **k: None),
                                 "info": staticmethod(lambda *a, **k: None),
                                 "warning": staticmethod(lambda *a, **k: None)})()
        cache = Cache(db_pool, logger)
        titles = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            cache.album_tracks("imminence")
        )
        assert titles == [
            "/home/luftiy/Musik/track1.mp3",
            "/home/luftiy/Musik/track2.mp3",
            "/home/luftiy/Musik/track3.mp3",
        ], f"local library must win over MusicBrainz row, got {titles!r}"

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(check())
