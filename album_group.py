"""Group the flat local music library into albums.

Filename patterns in the library are highly structured
("Label, Artist - Artist - Title.mp3", "Artist - Title.mp3", ...), so we can
derive (artist, title) per file, then cluster by artist. Tracks from the same
artist that share a MusicBrainz release belong to the same album and are linked
in the ``album_tracks`` table, so ``/play album`` autocomplete can recommend
them.

Pure functions live here; the DB + MusicBrainz plumbing stays in BotClass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# Noise suffixes YouTube rippers leave on titles.
_NOISE_PATTERNS = (
    r"\(official (audio|video|music video|lyric video|visualizer|stream video|animated[^)]*)\)",
    r"\[official (audio|video|music video|lyric video|visualizer|stream video|animated[^\]]*)\]",
    r"\((lyrics?|lyric video)\)",
    r"\[(lyrics?|lyric video)\]",
    r"\((320k[a-z]*)\)",
    r"\(\d+k[a-z]*\)$",
    r"\[va[aá]al remix\]",
    r"\([^\)]*remix\)",
    r"\(feat\.[^\)]*\)",
    r"\[feat\.[^\]]*\]",
    r"\(ft\.[^\)]*\)",
    r"\[ft\.[^\]]*\]",
    r"\(bonus track\)",
    r"\(acoustic[^)]*\)",
    r"\(live[^)]*\)",
    r"\(spi\)ritual",
    r"\(\d{4}\)",
    r"\d{4}-\d{2}-\d{2} - ",
)
_NOISE_RE = re.compile("|".join(_NOISE_PATTERNS), re.IGNORECASE)
_FEAT_RE = re.compile(r"^(.*?)[\s(–-]*(feat\.?|ft\.?)[\s(]*[^)\]]*[\])]?\s*$", re.IGNORECASE)
_DASH_RE = re.compile(r"\s+[-–—]\s+")
# Leading record-label prefixes that are NOT artist names.
_LABEL_NOISE = ("records", "music", "vevo", "official", "tutorial", "toppop")


@dataclass
class LibraryFile:
    """One parsed library file."""

    path: Path
    artist: str | None
    title: str | None
    source: str  # 'folder' | 'tag' | 'filename' | 'unknown'
    album: str | None = None  # folder-derived album name (Task 4 pseudo albums)

    @property
    def stem(self) -> str:
        return self.path.stem


def clean_title(title: str) -> str:
    """Strip YouTube rip noise (official video, (feat. ...), quality tags, etc.)."""
    t = _NOISE_RE.sub("", title)
    t = _FEAT_RE.sub(r"\1", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—\t")
    return t


def parse_filename(stem: str) -> tuple[str | None, str | None]:
    """Derive (artist, title) from a filename stem.

    Handles the patterns seen in the library:
      "Label, Artist - Artist - Title"      -> (artist, title)
      "Artist - Title"                       -> (artist, title)
      "Something else entirely"                -> (None, stem)
    """
    parts = [p.strip() for p in _DASH_RE.split(stem) if p.strip()]
    if not parts:
        return None, None
    if len(parts) == 1:
        return None, clean_title(parts[0])
    if len(parts) == 2:
        return parts[0], clean_title(parts[1])
    # 3+ parts: drop the leading label segment when the second equals the third
    if len(parts) >= 3 and parts[1].lower() == parts[2].lower():
        return parts[1], clean_title(parts[-1])
    if len(parts) >= 3:
        return parts[0], clean_title(parts[-1])
    return None, clean_title(parts[-1])


def read_tags(path: Path) -> tuple[str | None, str | None]:
    """Best-effort ID3 artist/album via ffprobe (mutagen is not installed)."""
    import json
    import subprocess

    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-show_entries", "format_tags=artist,album,title,album_artist",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode != 0:
            return None, None
        tags = (json.loads(proc.stdout or "{}").get("format") or {}).get("tags") or {}
        artist = (tags.get("artist") or tags.get("album_artist") or "").strip() or None
        album = (tags.get("album") or "").strip() or None
        return artist, album
    except Exception:
        return None, None


def folder_artist_album(path: Path, root: Path) -> tuple[str | None, str | None]:
    """Derive (artist, album) from the folder layout under the library root.

    "<root>/<Artist>/<Album>/track.mp3" -> (Artist, Album)
    "<root>/<Artist>/track.mp3"          -> (Artist, None)
    "<root>/track.mp3"                    -> (None, None)
    """
    try:
        rel = path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return None, None
    parts = rel.parts[:-1]  # drop the filename; keep the directory parts
    if not parts:
        return None, None
    if len(parts) == 1:
        return parts[0], None
    return parts[0], parts[-1]


def parse_library(files: list[Path], root: Path | None = None) -> list[LibraryFile]:
    """Parse every library file into a LibraryFile.

    Folder structure wins when a root is given ("Artist/Album/track.mp3"), then
    ID3 tags, then the filename pattern.
    """
    out: list[LibraryFile] = []
    for path in files:
        folder_artist = folder_album = None
        if root is not None:
            folder_artist, folder_album = folder_artist_album(path, root)
        tag_artist, tag_album = read_tags(path)
        fn_artist, fn_title = parse_filename(path.stem)
        artist = folder_artist or tag_artist or fn_artist
        album = folder_album or tag_album or None
        title = fn_title or path.stem
        source = "folder" if folder_artist else ("tag" if tag_artist else ("filename" if fn_artist else "unknown"))
        out.append(LibraryFile(path=path, artist=artist, title=title, source=source, album=album))
    return out


def _normalize_artist(name: str) -> str:
    """Collapse label noise into the real artist name.

    "Fearless Records, Ice Nine Kills" -> "Ice Nine Kills"
    "Nuclear Blast Records, Majestica" -> "Majestica"
    "Seek & Strike" -> "Seek & Strike" (kept; not label noise)
    """
    lowered = name.lower()
    if "," in name and any(tok in lowered for tok in _LABEL_NOISE):
        # Take the segment after the comma that is NOT label noise.
        for part in reversed([p.strip() for p in name.split(",") if p.strip()]):
            if not any(tok in part.lower() for tok in _LABEL_NOISE):
                return part
    return name


def group_by_artist(entries: list[LibraryFile]) -> dict[str, list[LibraryFile]]:
    """Cluster library files by artist (case-insensitive key, original spelling kept)."""
    groups: dict[str, list[LibraryFile]] = {}
    for entry in entries:
        if not entry.artist:
            continue
        key = _normalize_artist(entry.artist).lower()
        groups.setdefault(key, []).append(entry)
    return groups


def group_by_artist_album(entries: list[LibraryFile]) -> dict[tuple[str, str | None], list[LibraryFile]]:
    """Cluster library files by (artist, album) — album is folder-derived when present.

    Folder-derived albums (``Artist/Album/track.mp3``) are distinct groups per
    folder; files without a folder album fall back to artist-only clustering.
    """
    groups: dict[tuple[str, str | None], list[LibraryFile]] = {}
    for entry in entries:
        if not entry.artist:
            continue
        key = (_normalize_artist(entry.artist).lower(), (entry.album or '').lower() or None)
        groups.setdefault(key, []).append(entry)
    return groups