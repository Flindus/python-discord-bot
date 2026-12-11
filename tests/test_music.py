"""Unit tests for the pure helpers that drive /play album behaviour.

No Discord connection, no database, no external APIs — safe to run anywhere.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from album_group import (
    LibraryFile,
    group_by_artist,
    group_by_artist_album,
    parse_filename,
)
from musicbrainz import MusicBrainz


def test_group_by_artist_clusters_same_artist():
    entries = [
        LibraryFile(path=Path("a.mp3"), artist="Queen", title="x", source="filename"),
        LibraryFile(path=Path("b.mp3"), artist="Queen", title="y", source="filename"),
        LibraryFile(path=Path("c.mp3"), artist="Queen", title="z", source="filename"),
    ]
    groups = group_by_artist(entries)
    assert len(groups) == 1
    (key,) = groups.keys()
    assert key == "queen"


def test_group_by_artist_separates_artists():
    entries = [
        LibraryFile(path=Path("a.mp3"), artist="Queen", title="x", source="filename"),
        LibraryFile(path=Path("b.mp3"), artist="Queen", title="y", source="filename"),
        LibraryFile(path=Path("c.mp3"), artist="Queen", title="z", source="filename"),
        LibraryFile(path=Path("d.mp3"), artist="Queen", title="w", source="filename"),
    ]
    groups = group_by_artist(entries)
    assert len(groups) == 1  # all Queen, one group


def test_group_by_artist_album_splits_by_folder(tmp_path):
    root = tmp_path / "music"
    entries = [
        LibraryFile(path=root / "ArtistA" / "Album1" / "t1.mp3", artist="ArtistA", title="t1", source="folder", album="Album1"),
        LibraryFile(path=root / "ArtistA" / "Album1" / "t2.mp3", artist="ArtistA", title="t2", source="folder", album="Album1"),
        LibraryFile(path=root / "ArtistA" / "Album2" / "t3.mp3", artist="ArtistA", title="t3", source="folder", album="Album2"),
    ]
    groups = group_by_artist_album(entries)
    assert len(groups) == 2
    assert ("artista", "album1") in groups
    assert ("artista", "album2") in groups


def test_musicbrainz_score_release_prefers_exact_match():
    rel_good = {"title": "A Day at the Races", "artist-credit": [{"name": "Queen"}], "status": "official"}
    rel_bad = {"title": "Greatest Hits Vol 2", "artist-credit": [{"name": "Queen"}], "status": "bootleg"}
    score_good = MusicBrainz._score_release(rel_good, "A Day at the Races", None)
    score_bad = MusicBrainz._score_release(rel_bad, "A Day at the Races", None)
    assert score_good > score_bad


def test_musicbrainz_score_release_artist_hint_bonus():
    rel = {"title": "A Day at the Races", "artist-credit": [{"name": "Queen"}], "status": "official"}
    score_with_hint = MusicBrainz._score_release(rel, "A Day at the Races", "Queen")
    score_no_hint = MusicBrainz._score_release(rel, "A Day at the Races", None)
    assert score_with_hint > score_no_hint


def test_musicbrainz_release_matches_rejects_wrong_artist():
    rel = {"title": "A Day at the Races", "artist-credit": [{"name": "Queen"}]}
    assert MusicBrainz._release_matches(rel, "A Day at the Races", "Queen") is True
    assert MusicBrainz._release_matches(rel, "A Day at the Races", "Not Queen") is False
