"""Non-destructive tests for the local library scanner + album grouping.

Covers the AGENTS.md "Required tests" table (local track handling, temp
files, folder-derived metadata). DB-dependent cases run against a
disposable database when one is reachable and are skipped otherwise.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from album_group import (
    LibraryFile,
    clean_title,
    folder_artist_album,
    group_by_artist,
    group_by_artist_album,
    parse_filename,
    parse_library,
)
from cache import Cache


# ---------------------------------------------------------------- filename parsing

def test_parse_filename_artist_title():
    assert parse_filename("Queen - A Day at the Races") == ("Queen", "A Day at the Races")


def test_parse_filename_label_prefix():
    artist, title = parse_filename("Fearless Records, Ice Nine Kills - The Great Metal")
    assert artist == "Fearless Records, Ice Nine Kills"
    assert title == "The Great Metal"


def test_parse_filename_single_part():
    artist, title = parse_filename("Something else entirely")
    assert artist is None
    assert title == "Something else entirely"


def test_clean_title_strips_noise():
    assert clean_title("Song (Official Video)") == "Song"
    assert clean_title("Song (feat. Somebody)") == "Song"
    assert clean_title("Song [Lyrics]") == "Song"


def test_normalize_artist_via_group():
    # group_by_artist keys on the normalised artist name
    entries = [
        LibraryFile(path=Path("a.mp3"), artist="Fearless Records, Ice Nine Kills", title="x", source="filename"),
        LibraryFile(path=Path("b.mp3"), artist="Ice Nine Kills", title="y", source="filename"),
    ]
    groups = group_by_artist(entries)
    assert len(groups) == 1
    (key,) = groups.keys()
    assert "ice nine kills" in key


# ---------------------------------------------------------------- folder pseudo albums (Task 4)

def test_folder_artist_album_two_levels(tmp_path):
    root = tmp_path / "music"
    f = root / "ArtistA" / "Album1" / "track1.mp3"
    assert folder_artist_album(f, root) == ("ArtistA", "Album1")


def test_folder_artist_album_one_level(tmp_path):
    root = tmp_path / "music"
    f = root / "ArtistB" / "track.mp3"
    assert folder_artist_album(f, root) == ("ArtistB", None)


def test_folder_artist_album_flat_file(tmp_path):
    root = tmp_path / "music"
    f = root / "track.mp3"
    assert folder_artist_album(f, root) == (None, None)


def test_parse_library_prefers_folder_metadata(tmp_path):
    root = tmp_path / "music"
    root.mkdir(parents=True)
    (root / "ArtistA" / "Album1").mkdir(parents=True)
    f = root / "ArtistA" / "Album1" / "01 - Track.mp3"
    f.write_bytes(b"")  # empty file: ffprobe fails -> filename fallback
    entries = parse_library([f], root=root)
    assert len(entries) == 1
    assert entries[0].artist == "ArtistA"
    assert entries[0].album == "Album1"
    assert entries[0].source == "folder"


def test_group_by_artist_album_splits_folders(tmp_path):
    root = tmp_path / "music"
    files = [
        root / "ArtistA" / "Album1" / "t1.mp3",
        root / "ArtistA" / "Album1" / "t2.mp3",
        root / "ArtistA" / "Album2" / "t3.mp3",
        root / "ArtistB" / "flat.mp3",
    ]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"")
    entries = parse_library(files, root=root)
    groups = group_by_artist_album(entries)
    keys = {k for k in groups if k[0] == "artista"}
    assert ("artista", "album1") in keys
    assert ("artista", "album2") in keys
    assert any(k == ("artistb", None) for k in groups)


# ---------------------------------------------------------------- audio/temp filtering

def test_is_audio_filename():
    assert Cache.is_audio_filename("song.mp3")
    assert Cache.is_audio_filename("SONG.M4A")
    assert not Cache.is_audio_filename("song.txt")
    assert not Cache.is_audio_filename("no_extension")


def test_is_temp_file():
    assert Cache.is_temp_file("song.mp3.part")
    assert Cache.is_temp_file("song.f140")
    assert not Cache.is_temp_file("song.mp3")


@pytest.mark.parametrize("name", ["song.part", "song.ytdl", "song.f140", "song.tmp"])
def test_temp_suffixes_not_indexed(name):
    assert Cache.is_temp_file(name)
    assert not Cache.is_audio_filename(name) or not Cache.is_temp_file(name)
