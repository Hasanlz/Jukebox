"""Import a completed torrent into the library, safely and idempotently.

This is the only module allowed to turn untrusted torrent contents into a
named, tagged, verified local track.  It deliberately knows nothing about
qBittorrent: the caller hands it a completed content path (plus the optional
torrent file list), the wanted occurrences and a quality ceiling.

The pipeline is:

1. discover FLAC/MP3 files, ignoring scene junk and refusing symlinks;
2. extract ``.zip``/``.rar``/``.7z`` archives into a private temporary tree,
   validating every member before writing anything;
3. probe each file with mutagen (the bytes, not the release title, decide the
   quality) and map it to a wanted track using tags first, filenames second and
   duration as a tie-breaker;
4. write only the wanted tracks through a ``.part`` file, atomically replace,
   tag with the existing engine helpers and write the lyrics sidecar.

Running the importer again after a crash is safe: identical files are left
alone, different files at the same path are never silently overwritten.
"""

from __future__ import annotations

import importlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO, Protocol, runtime_checkable

from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

from jukebox import tags
from jukebox.bytesource import ByteSource, HttpByteSource
from jukebox.domain import Quality, Track
from jukebox.lyrics import LyricsSource
from jukebox.naming import Naming
from jukebox.queue._model import OccurrenceKind, WantedOccurrence
from jukebox.text import (
    clean_album_tag,
    duration_score,
    normalize,
    similarity,
)

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = frozenset({".flac", ".mp3"})
ARCHIVE_EXTENSIONS = frozenset({".zip", ".rar", ".7z"})
_IGNORED_EXTENSIONS = frozenset(
    {
        ".cue",
        ".log",
        ".nfo",
        ".sfv",
        ".txt",
        ".m3u",
        ".m3u8",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".bmp",
        ".webp",
        ".pdf",
    }
)
_DEFAULT_MAX_EXTRACTED = 2 * 1024 * 1024 * 1024
_DEFAULT_MAX_RATIO = 200.0
_DEFAULT_MAX_DEPTH = 1
_DEFAULT_MAX_MEMBERS = 10_000
_ZERO_MD5 = b"\x00" * 16
_VA_NAMES = frozenset({"va", "various artists", "variousartist", "various artist"})

# Placeholder selector patterns for filenames such as ``01 - Title``,
# ``Artist - Album - 01 - Title``, ``1-01 Title`` and ``CD1/01 ...``.
_DISC_FOLDER = re.compile(r"^(?:cd|disc|disk)\s*0*(\d+)$", re.IGNORECASE)
_DISC_PREFIX = re.compile(
    r"^(?:cd|disc|disk)\s*0*(\d+)[\s._-]+(.*)$", re.IGNORECASE
)
_DISC_TRACK = re.compile(r"^0*(\d{1,2})[-_.]0*(\d{1,3})[\s._-]+(.*)$")
_LEADING_NUMBER = re.compile(r"^0*(\d{1,3})[\s._-]+(.*)$")
_PURE_NUMBER = re.compile(r"^0*(\d{1,3})(?:\s*[/-]\s*\d+)?$")


# ---------------------------------------------------------------------------
# Public value objects
# ---------------------------------------------------------------------------


class ImportStatus(StrEnum):
    IMPORTED = "imported"
    SKIPPED = "skipped"
    MISSING = "missing"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class TrackImport:
    """The result for one wanted occurrence."""

    occurrence_key: str
    track: Track
    status: ImportStatus
    path: Path | None = None
    quality: Quality | None = None
    fell_back: bool = False
    reason: str | None = None
    source: Path | None = None

    @property
    def imported(self) -> bool:
        return self.status in (ImportStatus.IMPORTED, ImportStatus.SKIPPED)

    @property
    def actual_quality(self) -> Quality | None:
        return self.quality

    @property
    def imported_path(self) -> Path | None:
        return self.path


@dataclass(frozen=True, slots=True)
class ImportReport:
    tracks: tuple[TrackImport, ...] = ()
    used_files: tuple[Path, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def imported(self) -> tuple[TrackImport, ...]:
        return tuple(
            item
            for item in self.tracks
            if item.status in (ImportStatus.IMPORTED, ImportStatus.SKIPPED)
        )

    @property
    def results(self) -> tuple[TrackImport, ...]:
        return self.tracks

    @property
    def items(self) -> tuple[TrackImport, ...]:
        return self.tracks

    @property
    def skipped(self) -> tuple[TrackImport, ...]:
        return tuple(item for item in self.tracks if item.status is ImportStatus.SKIPPED)

    @property
    def missing(self) -> tuple[TrackImport, ...]:
        return tuple(item for item in self.tracks if item.status is ImportStatus.MISSING)

    @property
    def failed(self) -> tuple[TrackImport, ...]:
        return tuple(item for item in self.tracks if item.status is ImportStatus.FAILED)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.failed

    @property
    def complete(self) -> bool:
        return self.ok


def _default_naming() -> Naming:
    return Naming("{artist}/{album}", "{tracknumber} - {title}")


@dataclass(frozen=True, slots=True)
class ImportOptions:
    ceiling: Quality = Quality.CD
    allow_better: bool = False
    naming: Naming = field(default_factory=_default_naming)
    lyrics: LyricsSource | None = None
    source: ByteSource | None = None
    match_threshold: float = 0.58
    ambiguity_margin: float = 0.02
    max_extracted_bytes: int = _DEFAULT_MAX_EXTRACTED
    max_archive_ratio: float = _DEFAULT_MAX_RATIO
    max_archive_depth: int = _DEFAULT_MAX_DEPTH
    max_archive_members: int = _DEFAULT_MAX_MEMBERS
    temp_dir: Path | None = None
    #: Called between files.  Returning true raises :class:`ImportCancelled`
    #: before the next file is written; files already imported stay in place
    #: and a re-run skips them, so the interruption is safe and idempotent.
    cancel: Callable[[], bool] | None = None


class ImportCancelled(KeyboardInterrupt):
    """Raised between files when the caller asks to stop an import.

    It deliberately derives from ``BaseException`` rather than ``Exception``:
    the acquisition runner reports exceptions as import failures, while a
    user-requested hold must leave the wanted rows pending for the next run.
    """


@runtime_checkable
class Importer(Protocol):
    def import_completed(
        self,
        content_path: str | Path,
        files: Sequence[Any] | None = None,
        occurrences: Sequence[WantedOccurrence | Track] | None = None,
        *,
        ceiling: Quality | None = None,
        quality: Quality | None = None,
        allow_better: bool | None = None,
        options: ImportOptions | None = None,
        wanted: Sequence[WantedOccurrence | Track] | None = None,
        file_list: Sequence[Any] | None = None,
    ) -> ImportReport: ...


# ---------------------------------------------------------------------------
# Quality classification (same ladder as ticket 08)
# ---------------------------------------------------------------------------


def classify_flac(bit_depth: int | None, sample_rate: int | None) -> Quality | None:
    """Classify FLAC bytes, never guessing when streaminfo is unknown.

    Both dimensions matter: CD is 16-bit at 48 kHz or less.  Either a deeper
    stream or a higher sample rate is Hi-Res, split at the 96 kHz boundary,
    so a 16-bit 192 kHz file is above a CD ceiling like a 24-bit one is.
    """
    if not bit_depth or not sample_rate:
        return None
    if bit_depth <= 16 and sample_rate <= 48_000:
        return Quality.CD
    if sample_rate <= 96_000:
        return Quality.HIRES_96
    return Quality.HIRES_192


def classify_mp3(_bitrate: int | None = None) -> Quality:
    return Quality.LOSSY


# ---------------------------------------------------------------------------
# Probing and matching helpers
# ---------------------------------------------------------------------------


class _AudioError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _AudioInfo:
    path: Path
    format: str
    quality: Quality
    duration: float | None
    sample_rate: int
    channels: int
    bits_per_sample: int | None
    bitrate: int | None
    total_samples: int | None = None
    md5: bytes | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    track_number: int | None = None
    disc_number: int | None = None
    year: int | None = None


def _sniff(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError as error:
        raise _AudioError(str(error)) from error
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3"):
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    return None


def _first(container: Any, keys: Sequence[str]) -> str | None:
    for key in keys:
        try:
            value = container.get(key)
        except (AttributeError, KeyError):
            continue
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _id3_text(tags: Any, key: str) -> str | None:
    if tags is None:
        return None
    try:
        frame = tags.get(key)
    except (AttributeError, KeyError):
        return None
    if frame is None:
        return None
    texts = getattr(frame, "text", None)
    if texts:
        return str(texts[0]).strip() or None
    return str(frame).strip() or None


def _parse_int(value: str | None) -> int | None:
    if not value:
        return None
    match = re.match(r"\s*0*(\d+)", value)
    return int(match.group(1)) if match else None


def _parse_year(value: str | None) -> int | None:
    if not value:
        return None
    match = re.search(r"(19|20)\d{2}", value)
    return int(match.group(0)) if match else None


def _probe(path: Path) -> _AudioInfo:
    kind = _sniff(path)
    if kind is None:
        raise _AudioError("not a recognised FLAC or MP3 stream")
    try:
        if kind == "flac":
            audio = FLAC(str(path))
            info = audio.info
            if not info.sample_rate or not info.channels or not info.bits_per_sample:
                raise _AudioError("impossible FLAC streaminfo")
            quality = classify_flac(info.bits_per_sample, info.sample_rate)
            if quality is None:
                raise _AudioError("FLAC streaminfo has no usable quality")
            return _AudioInfo(
                path=path,
                format="flac",
                quality=quality,
                duration=float(info.length) if info.length else None,
                sample_rate=int(info.sample_rate),
                channels=int(info.channels),
                bits_per_sample=int(info.bits_per_sample),
                bitrate=None,
                total_samples=int(info.total_samples) if info.total_samples else None,
                md5=getattr(info, "md5_signature", None),
                title=_first(audio, ("title",)),
                artist=_first(audio, ("artist",)),
                album=_first(audio, ("album",)),
                album_artist=_first(
                    audio, ("albumartist", "album artist", "album_artist")
                ),
                track_number=_parse_int(
                    _first(audio, ("tracknumber", "track", "track number"))
                ),
                disc_number=_parse_int(
                    _first(audio, ("discnumber", "disc", "disc number"))
                ),
                year=_parse_year(_first(audio, ("date", "year", "originaldate"))),
            )
        audio = MP3(str(path))
        info = audio.info
        if not info.bitrate or not info.sample_rate or not info.channels:
            raise _AudioError("impossible MPEG streaminfo")
        tags = audio.tags
        return _AudioInfo(
            path=path,
            format="mp3",
            quality=classify_mp3(info.bitrate),
            duration=float(info.length) if info.length else None,
            sample_rate=int(info.sample_rate),
            channels=int(info.channels),
            bits_per_sample=None,
            bitrate=int(info.bitrate),
            title=_id3_text(tags, "TIT2"),
            artist=_id3_text(tags, "TPE1"),
            album=_id3_text(tags, "TALB"),
            album_artist=_id3_text(tags, "TPE2"),
            track_number=_parse_int(_id3_text(tags, "TRCK")),
            disc_number=_parse_int(_id3_text(tags, "TPOS")),
            year=_parse_year(
                _id3_text(tags, "TDRC") or _id3_text(tags, "TYER")
            ),
        )
    except MutagenError as error:
        raise _AudioError(str(error)) from error


def _same_audio(left: _AudioInfo, right: _AudioInfo) -> bool:
    """True when two files carry the same audio, ignoring metadata blocks."""
    if left.format != right.format:
        return False
    if left.format == "flac":
        if (
            left.md5
            and right.md5
            and left.md5 != _ZERO_MD5
            and right.md5 != _ZERO_MD5
        ):
            return left.md5 == right.md5
        return (
            left.sample_rate,
            left.channels,
            left.bits_per_sample,
            left.total_samples,
        ) == (
            right.sample_rate,
            right.channels,
            right.bits_per_sample,
            right.total_samples,
        )
    return (
        round(left.duration or 0.0, 3),
        left.sample_rate,
        left.channels,
        left.bitrate,
    ) == (
        round(right.duration or 0.0, 3),
        right.sample_rate,
        right.channels,
        right.bitrate,
    )


def _strictly_better(new: _AudioInfo, existing: _AudioInfo) -> bool:
    """Whether replacing ``existing`` with ``new`` is an upgrade.

    The Quality enum has only three rungs, so 24/48 and 24/96 both classify
    as HIRES_96.  Comparing the enum alone refused a 24/96 master in favour
    of an existing 24/48 copy.  Refine equal tiers by bit depth, then sample
    rate, then lossy bitrate.
    """

    if new.quality is None or existing.quality is None:
        return False

    def rank(info: _AudioInfo) -> tuple[int, int, int, int]:
        return (
            int(info.quality),
            info.bits_per_sample or 0,
            info.sample_rate,
            info.bitrate or 0,
        )

    return rank(new) > rank(existing)


def _parse_filename(path: Path) -> dict[str, Any]:
    """Best-effort fields from the common scene/album folder patterns."""
    stem = path.name
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    fields: dict[str, Any] = {
        "title": None,
        "artist": None,
        "album": None,
        "track_number": None,
        "disc_number": None,
    }

    for parent in reversed(path.parents):
        match = _DISC_FOLDER.match(parent.name.strip())
        if match:
            fields["disc_number"] = int(match.group(1))
            break

    match = _DISC_PREFIX.match(stem)
    if match:
        fields["disc_number"] = int(match.group(1))
        stem = match.group(2).strip()

    match = _DISC_TRACK.match(stem)
    if match:
        fields["disc_number"] = int(match.group(1))
        fields["track_number"] = int(match.group(2))
        fields["title"] = match.group(3).strip()
        return fields

    match = _LEADING_NUMBER.match(stem)
    if match:
        fields["track_number"] = int(match.group(1))
        stem = match.group(2).strip()

    parts = [part.strip() for part in re.split(r"\s+-\s+", stem) if part.strip()]
    if len(parts) == 1:
        # Scene style without spaces: Artist-Album-01-Title.
        chunks = [chunk.strip() for chunk in stem.split("-") if chunk.strip()]
        numeric = [
            index
            for index, chunk in enumerate(chunks)
            if _PURE_NUMBER.match(chunk)
        ]
        if numeric and numeric[0] > 0:
            index = numeric[0]
            fields["track_number"] = int(
                _PURE_NUMBER.match(chunks[index]).group(1)  # type: ignore[union-attr]
            )
            if index >= 2:
                fields["artist"] = chunks[0]
                fields["album"] = " ".join(chunks[1:index])
            elif index == 1:
                fields["artist"] = chunks[0]
            fields["title"] = "-".join(chunks[index + 1 :]).strip() or None
        elif len(chunks) >= 2:
            fields["artist"] = chunks[0]
            fields["title"] = "-".join(chunks[1:]).strip() or None
        else:
            fields["title"] = stem.strip() or None
        return fields

    numeric_indexes = [
        index for index, part in enumerate(parts) if _PURE_NUMBER.match(part)
    ]
    if numeric_indexes:
        index = numeric_indexes[0]
        fields["track_number"] = int(
            _PURE_NUMBER.match(parts[index]).group(1)  # type: ignore[union-attr]
        )
        if index >= 2:
            fields["artist"] = parts[0]
            fields["album"] = " - ".join(parts[1:index])
        elif index == 1:
            fields["artist"] = parts[0]
        fields["title"] = " - ".join(parts[index + 1 :]).strip() or None
        return fields

    if len(parts) >= 3:
        fields["artist"] = parts[0]
        fields["album"] = parts[1]
        fields["title"] = " - ".join(parts[2:]).strip() or None
    elif len(parts) == 2:
        fields["artist"] = parts[0]
        fields["title"] = parts[1]
    else:
        fields["title"] = parts[0] if parts else None
    return fields


@dataclass(frozen=True, slots=True)
class _Candidate:
    path: Path
    origin: Path
    info: _AudioInfo | None = None
    corrupt_reason: str | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    track_number: int | None = None
    disc_number: int | None = None
    year: int | None = None
    duration: float | None = None
    tags_used: bool = False

    @property
    def quality(self) -> Quality | None:
        return None if self.info is None else self.info.quality

    @property
    def format(self) -> str | None:
        return None if self.info is None else self.info.format


#: A filename must score at least this well against a wanted track before the
#: rest of an album pack is skipped; anything less downloads the whole pack
#: so tags can still decide the match.
SELECT_FILE_THRESHOLD = 0.65
#: If two files score this close to a wanted track, the name is not decisive.
SELECT_FILE_MARGIN = 0.15


def pack_files_for_tracks(
    files: Sequence[str],
    tracks: Sequence[Track],
    *,
    threshold: float = SELECT_FILE_THRESHOLD,
    margin: float = SELECT_FILE_MARGIN,
) -> list[int] | None:
    """Indexes of the files that carry the wanted tracks, or ``None``.

    ``None`` means "do not skip anything": a pack whose filenames cannot be
    matched confidently (no tags are readable before download) must be
    fetched whole, or the import would miss the track.
    """

    candidates: list[tuple[int, _Candidate]] = []
    for index, name in enumerate(files):
        path = Path(name)
        if path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        parsed = _parse_filename(path)
        candidates.append(
            (
                index,
                _Candidate(
                    path=path,
                    origin=path,
                    title=parsed["title"],
                    artist=parsed["artist"],
                    album=parsed["album"],
                    track_number=parsed["track_number"],
                    disc_number=parsed["disc_number"],
                ),
            )
        )
    if not candidates:
        return None

    chosen: set[int] = set()
    for track in tracks:
        ranked = sorted(
            ((_score(track, candidate), index) for index, candidate in candidates),
            key=lambda pair: (-pair[0], pair[1]),
        )
        best_score, best_index = ranked[0]
        if best_score < threshold:
            return None
        if (
            len(ranked) > 1
            and ranked[1][0] >= threshold
            and best_score - ranked[1][0] < margin
        ):
            return None
        chosen.add(best_index)
    return sorted(chosen)


def _candidate(path: Path, origin: Path) -> _Candidate:
    filename = _parse_filename(path)
    try:
        info = _probe(path)
    except _AudioError as error:
        return _Candidate(
            path=path,
            origin=origin,
            corrupt_reason=f"corrupt audio: {error}",
            title=filename["title"],
            artist=filename["artist"],
            album=filename["album"],
            track_number=filename["track_number"],
            disc_number=filename["disc_number"],
        )

    tagged = any(
        value is not None
        for value in (
            info.title,
            info.artist,
            info.album,
            info.album_artist,
            info.track_number,
            info.disc_number,
        )
    )
    return _Candidate(
        path=path,
        origin=origin,
        info=info,
        title=info.title or filename["title"],
        artist=info.artist or filename["artist"],
        album=info.album or filename["album"],
        album_artist=info.album_artist,
        track_number=(
            info.track_number
            if info.track_number is not None
            else filename["track_number"]
        ),
        disc_number=(
            info.disc_number
            if info.disc_number is not None
            else filename["disc_number"]
        ),
        year=info.year,
        duration=info.duration,
        tags_used=tagged,
    )


def _artist_score(wanted: Track, candidate: _Candidate) -> float:
    left_names = [wanted.artist, wanted.album_artist]
    right_names = [candidate.artist, candidate.album_artist]
    best = 0.0
    for left in left_names:
        if not left:
            continue
        for right in right_names:
            if not right:
                continue
            if normalize(left) in _VA_NAMES and normalize(right) in _VA_NAMES:
                best = 1.0
            else:
                best = max(best, similarity(left, right))
    return best


def _number_score(left: int | None, right: int | None) -> float:
    if left is None or right is None:
        return 0.5
    return 1.0 if left == right else 0.0


def _score(wanted: Track, candidate: _Candidate) -> float:
    title = similarity(wanted.title, candidate.title)
    artist = _artist_score(wanted, candidate)
    album = (
        similarity(wanted.album, candidate.album)
        if wanted.album and candidate.album
        else 0.5
    )
    track = _number_score(wanted.track_number, candidate.track_number)
    disc = _number_score(wanted.disc_number, candidate.disc_number)
    seconds = (
        int(round(candidate.duration))
        if candidate.duration is not None
        else None
    )
    duration = duration_score(wanted.duration_seconds, seconds)
    score = (
        0.55 * title
        + 0.15 * artist
        + 0.10 * album
        + 0.12 * track
        + 0.03 * disc
        + 0.05 * duration
    )
    # A file on the wrong disc/track must not win just because its title is
    # identical: multi-disc sets and bonus editions reuse titles.
    if (
        wanted.track_number is not None
        and candidate.track_number is not None
        and wanted.track_number != candidate.track_number
    ):
        score *= 0.5
    if (
        wanted.disc_number is not None
        and candidate.disc_number is not None
        and wanted.disc_number != candidate.disc_number
    ):
        score *= 0.5
    return score


def _tag_track(track: Track, candidate: _Candidate) -> Track:
    """The track metadata to write into the imported file.

    When the audio came from a pack for a *different* album than the one the
    platform names (a compilation that carries the same recording), the file
    must keep the source release's identity: its album, track number and
    year.  Tagging it with the platform's album would claim the audio is
    from a release that was never downloaded.
    """

    album = clean_album_tag(candidate.album)
    if not album or normalize(album) == normalize(clean_album_tag(track.album)):
        return track
    return replace(
        track,
        album=album,
        album_artist=candidate.album_artist or track.album_artist,
        track_number=(
            candidate.track_number
            if candidate.track_number is not None
            else track.track_number
        ),
        disc_number=(
            candidate.disc_number
            if candidate.disc_number is not None
            else track.disc_number
        ),
        year=candidate.year if candidate.year is not None else track.year,
    )


def _group_key(track: Track) -> str:
    native = track.native_id or track.id
    return "|".join(
        (
            track.platform or "",
            native,
            str(track.disc_number or 1),
            str(track.track_number),
            normalize(track.title),
            normalize(track.artist),
            normalize(track.album),
        )
    )


@dataclass(slots=True)
class _WantedGroup:
    key: str
    track: Track
    occurrences: list[WantedOccurrence]
    #: Playlist position, when this group is one entry of a playlist.  The
    #: file is numbered by that position, not by the position of the track
    #: on whichever album the release happens to be.
    position: int | None = None


@dataclass(frozen=True, slots=True)
class _Assigned:
    group: _WantedGroup
    candidate: _Candidate | None
    reason: str | None = None


def _group_wanted(wanted: Sequence[WantedOccurrence]) -> list[_WantedGroup]:
    groups: dict[str, _WantedGroup] = {}
    for occurrence in wanted:
        key = _group_key(occurrence.track)
        group = groups.get(key)
        if group is None:
            groups[key] = _WantedGroup(
                key,
                occurrence.track,
                [occurrence],
                position=_playlist_position(occurrence),
            )
        else:
            group.occurrences.append(occurrence)
            if group.position is None:
                group.position = _playlist_position(occurrence)
    return list(groups.values())


def _playlist_position(occurrence: WantedOccurrence) -> int | None:
    if occurrence.kind is not OccurrenceKind.PLAYLIST_ENTRY:
        return None
    position = getattr(occurrence, "position", None)
    return position if isinstance(position, int) and position > 0 else None


def _assign(
    groups: Sequence[_WantedGroup],
    candidates: Sequence[_Candidate],
    threshold: float,
    margin: float,
    error_reason: str | None,
) -> list[_Assigned]:
    ranked: dict[str, list[tuple[float, _Candidate]]] = {
        group.key: sorted(
            ((_score(group.track, candidate), candidate) for candidate in candidates),
            key=lambda pair: (-pair[0], str(pair[1].path)),
        )
        for group in groups
    }
    assigned: dict[str, _Assigned] = {}
    used: set[Path] = set()
    order = sorted(
        groups,
        key=lambda group: (
            -(ranked[group.key][0][0] if ranked[group.key] else 0.0),
            group.key,
        ),
    )
    for group in order:
        available = [
            (score, candidate)
            for score, candidate in ranked[group.key]
            if candidate.path not in used
        ]
        if not available or available[0][0] < threshold:
            assigned[group.key] = _Assigned(
                group,
                None,
                error_reason or "missing track (no matching audio file)",
            )
            continue
        best_score, best = available[0]
        ambiguous = [
            candidate
            for score, candidate in available[1:]
            if score >= threshold and best_score - score < margin
        ]
        if ambiguous:
            assigned[group.key] = _Assigned(
                group,
                None,
                "ambiguous match: "
                + ", ".join(
                    [best.path.name] + sorted(item.path.name for item in ambiguous)
                ),
            )
            continue
        used.add(best.path)
        assigned[group.key] = _Assigned(group, best)
    return [assigned[group.key] for group in groups]


def _resolve_track(track: Track, candidate: _Candidate) -> Track:
    changes: dict[str, Any] = {}
    # Only fill fields the platform did not supply.  Track/disc/year are
    # deliberately not copied from the source file's tags: those tags belong
    # to the uploader's release file, not the platform's metadata, and the
    # tag writer must clear them when the platform has no value.  The one
    # intentional exception is a track taken from a *different* release,
    # where ``_tag_track`` keeps that source release's album identity.
    if track.album is None and candidate.album:
        album = clean_album_tag(candidate.album)
        if album:
            changes["album"] = album
    if track.album_artist is None:
        resolved_album_artist = candidate.album_artist or candidate.artist
        if resolved_album_artist:
            changes["album_artist"] = resolved_album_artist
    if track.duration_seconds is None and candidate.duration is not None:
        changes["duration_seconds"] = int(round(candidate.duration))
    return replace(track, **changes) if changes else track


# ---------------------------------------------------------------------------
# Archive extraction
# ---------------------------------------------------------------------------


class _ArchiveError(Exception):
    pass


class _UnsupportedArchive(_ArchiveError):
    pass


def _optional_module(name: str) -> Any | None:
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def _which(name: str) -> str | None:
    return shutil.which(name)


def _looks_missing_tool(error: BaseException) -> bool:
    text = f"{type(error).__name__}: {error}".lower()
    return any(
        marker in text
        for marker in (
            "cannot exec",
            "no such file",
            "not found",
            "unrar",
            "unar",
            "7z",
            "bsdtar",
            "tool",
        )
    )


def _archive_limits(
    sizes: Sequence[int],
    compressed: Sequence[int],
    *,
    max_bytes: int,
    max_ratio: float,
    max_members: int,
) -> int:
    if len(sizes) > max_members:
        raise _ArchiveError("archive has too many members")
    total = sum(sizes)
    if total > max_bytes:
        raise _ArchiveError("archive exceeds the extracted-size cap")
    compressed_total = sum(compressed)
    if total and compressed_total == 0:
        raise _ArchiveError("archive compression ratio is unbounded")
    if compressed_total and total / compressed_total > max_ratio:
        raise _ArchiveError("archive exceeds the compression-ratio cap")
    return total


def _member_path(name: str, size: int, mode: int | None = None) -> Path | None:
    if not name or "\x00" in name:
        raise _ArchiveError("archive member has an empty or invalid name")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise _ArchiveError(f"archive member has an absolute path: {name!r}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise _ArchiveError(f"archive member escapes its root: {name!r}")
    if not parts:
        return None
    if mode is not None:
        if stat.S_ISLNK(mode):
            raise _ArchiveError(f"archive member is a symlink: {name!r}")
        if (
            stat.S_ISCHR(mode)
            or stat.S_ISBLK(mode)
            or stat.S_ISFIFO(mode)
            or stat.S_ISSOCK(mode)
        ):
            raise _ArchiveError(f"archive member is a device: {name!r}")
    return Path(*parts)


def _member_target(root: Path, name: str, size: int, mode: int | None = None) -> Path | None:
    relative = _member_path(name, size, mode)
    if relative is None:
        return None
    target = root / relative
    resolved_root = root.resolve()
    resolved = target.resolve(strict=False)
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise _ArchiveError(f"archive member escapes its root: {name!r}")
    return target


def _copy_limited(source: BinaryIO, target: BinaryIO, limit: int) -> int:
    written = 0
    while True:
        chunk = source.read(1024 * 1024)
        if not chunk:
            break
        written += len(chunk)
        if written > limit:
            raise _ArchiveError("archive member is larger than declared")
        target.write(chunk)
    return written


def _audit_extracted(root: Path) -> int:
    total = 0
    for base, directories, files in os.walk(root, followlinks=False):
        for name in (*directories, *files):
            path = Path(base) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise _ArchiveError(f"archive produced a symlink: {path.name!r}")
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise _ArchiveError(f"archive produced a device: {path.name!r}")
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


_MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_VERBOSE_DATE = (
    rf"(?:{_MONTHS}\s+\d{{1,2}}\s+(?:\d{{1,2}}:\d{{2}}|\d{{4}})"
    r"|\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:\s+[+-]\d{4})?"
    r"|\d{2}-\d{2}-\d{4}\s+\d{1,2}:\d{2})"
)
_VERBOSE_MEMBER = re.compile(
    rf"^(?P<mode>[-dlbcps?][rwxstST-]{{9}}\S*)\s+(?P<before>.+?)"
    rf"\s+(?P<date>{_VERBOSE_DATE})\s+(?P<name>.*)$"
)
_VERBOSE_MODE = {
    "-": stat.S_IFREG,
    "d": stat.S_IFDIR,
    "l": stat.S_IFLNK,
    "c": stat.S_IFCHR,
    "b": stat.S_IFBLK,
    "p": stat.S_IFIFO,
    "s": stat.S_IFSOCK,
}


def _verbose_mode(token: str) -> int | None:
    if not token:
        return None
    return _VERBOSE_MODE.get(token[0])


def _parse_verbose_members(
    output: str,
) -> tuple[list[tuple[str, int, int | None]], list[str]]:
    entries: list[tuple[str, int, int | None]] = []
    unmatched: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _VERBOSE_MEMBER.match(line)
        if match is None:
            unmatched.append(line)
            continue
        tokens = match.group("before").split()
        if not tokens or not tokens[-1].isdigit():
            unmatched.append(line)
            continue
        name = match.group("name").strip()
        if not name:
            unmatched.append(line)
            continue
        entries.append(
            (name, int(tokens[-1]), _verbose_mode(match.group("mode")))
        )
    return entries, unmatched


def _parse_unrar_key_values(output: str) -> list[tuple[str, int, int | None]]:
    entries: list[tuple[str, int, int | None]] = []
    current: dict[str, str] = {}

    def flush() -> None:
        name = current.get("name", "").strip()
        if not name:
            return
        kind = current.get("type", "").strip().lower()
        mode: int | None = stat.S_IFREG
        if "link" in kind or "symbol" in kind:
            mode = stat.S_IFLNK
        elif "dir" in kind:
            mode = stat.S_IFDIR
        size_text = current.get("size", "0").strip()
        try:
            size = int(size_text.split()[0]) if size_text else 0
        except ValueError:
            size = 0
        entries.append((name, size, mode))

    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            current = {}
            continue
        if ":" in stripped:
            key, _, value = stripped.partition(":")
            current[key.strip().lower()] = value.strip()
    flush()
    return entries


_CUE_TRACK = re.compile(r"^TRACK\s+(\d+)\s+AUDIO", re.IGNORECASE)
_CUE_TITLE = re.compile(r'^TITLE\s+"?(.*?)"?$', re.IGNORECASE)
_CUE_PERFORMER = re.compile(r'^PERFORMER\s+"?(.*?)"?$', re.IGNORECASE)
_CUE_INDEX = re.compile(r"^INDEX\s+01\s+(\d+):(\d+):(\d+)", re.IGNORECASE)
_CUE_FILE = re.compile(r'^FILE\s+"?(.*?)"?\s+\w+', re.IGNORECASE)


def _checked_cue_image(
    cue: Path, candidate: Path, root: Path, displayed: str
) -> Path:
    current = candidate
    while True:
        if current.is_symlink():
            raise _ArchiveError(f"cue FILE target is a symlink: {displayed!r}")
        if current == cue.parent or current.parent == current:
            break
        current = current.parent
    resolved_root = root.resolve()
    resolved = candidate.resolve(strict=False)
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise _ArchiveError(f"cue FILE target escapes its root: {displayed!r}")
    return candidate


def _cue_image(cue: Path, root: Path) -> Path | None:
    """The audio image a cue sheet describes, if it sits beside the cue."""

    try:
        text = cue.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        match = _CUE_FILE.match(line.strip())
        if match is not None:
            name = match.group(1).strip()
            try:
                relative = _member_path(name, 0)
            except _ArchiveError as error:
                raise _ArchiveError(f"cue FILE target {name!r}: {error}") from error
            if relative is None:
                raise _ArchiveError("cue FILE target has an empty path")
            candidate = _checked_cue_image(
                cue, cue.parent / relative, root, name
            )
            if candidate.exists():
                return candidate
    images = sorted(cue.parent.glob("*.flac"))
    validated = [
        _checked_cue_image(cue, image, root, image.name) for image in images
    ]
    return validated[0] if len(validated) == 1 else None


def _cue_tracks(text: str) -> list[tuple[int, str, str, float]]:
    """(number, title, performer, start-seconds) for each cue track."""

    tracks: list[tuple[int, str, str, float]] = []
    number: int | None = None
    title = ""
    performer = ""
    start: float | None = None
    for raw in text.splitlines():
        line = raw.strip()
        match = _CUE_TRACK.match(line)
        if match is not None:
            if number is not None and start is not None:
                tracks.append((number, title, performer, start))
            number = int(match.group(1))
            title = ""
            performer = ""
            start = None
            continue
        if number is None:
            continue
        match = _CUE_TITLE.match(line)
        if match is not None and start is None:
            title = match.group(1)
            continue
        match = _CUE_PERFORMER.match(line)
        if match is not None and start is None:
            performer = match.group(1)
            continue
        match = _CUE_INDEX.match(line)
        if match is not None:
            start = (
                int(match.group(1)) * 60
                + int(match.group(2))
                + int(match.group(3)) / 75
            )
    if number is not None and start is not None:
        tracks.append((number, title, performer, start))
    return tracks


def _split_cue_image(image: Path, cue: Path, destination: Path) -> list[Path]:
    """Split one image FLAC into cue track files under ``destination``."""

    text = cue.read_text(encoding="utf-8", errors="replace")
    tracks = _cue_tracks(text)
    if not tracks:
        return []
    image_audio = FLAC(str(image))
    total = float(image_audio.info.length)
    album = (image_audio.get("album") or [""])[0]
    artist = (image_audio.get("artist") or [""])[0]
    destination.mkdir(parents=True, exist_ok=False)
    outputs: list[Path] = []
    for index, (number, title, performer, start) in enumerate(tracks):
        end = tracks[index + 1][3] if index + 1 < len(tracks) else total
        if end - start <= 0.25:
            continue
        safe_title = re.sub(r'[\\/:*?"<>|]', "_", title).strip() or f"Track {number}"
        output = destination / f"{number:02d} - {safe_title}.flac"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{end - start:.3f}",
                "-i",
                str(image),
                "-map",
                "0:a:0",
                "-c:a",
                "flac",
                str(output),
            ],
            check=True,
            capture_output=True,
        )
        audio = FLAC(str(output))
        audio["title"] = title
        audio["tracknumber"] = str(number)
        audio["tracktotal"] = str(len(tracks))
        if album:
            audio["album"] = album
        if performer or artist:
            audio["artist"] = performer or artist
        audio.save()
        outputs.append(output)
    return outputs


class _Discovery:
    def __init__(self, root: Path, options: ImportOptions) -> None:
        self._root = root
        self._options = options
        self._counter = 0
        self._budget = options.max_extracted_bytes
        self.errors: list[str] = []
        self.cue_files: list[Path] = []
        self.files: list[tuple[Path, Path]] = []
        self._consumed_images: set[Path] = set()
        self._split_cues_done: set[Path] = set()

    def collect(
        self, content_path: Path, files: Sequence[Any] | None
    ) -> list[tuple[Path, Path]]:
        if not content_path.exists():
            self.errors.append(f"content path does not exist: {content_path}")
            return []
        if content_path.is_symlink():
            self.errors.append(f"unsafe symlink: {content_path}")
            return []

        self._split_cues(content_path)

        if content_path.is_dir() and files:
            targets = self._listed_targets(content_path, files)
            if targets:
                for target in targets:
                    self._scan(target, target)
                return self.files
        self._scan(content_path, content_path)
        return self.files

    def _split_cues(
        self, content_path: Path, *, origin: Path | None = None
    ) -> None:
        """Turn a cue + single-image FLAC into track files.

        A pack that is one large FLAC plus a cue cannot be mapped to a wanted
        track, so the importer used to reject it.  When ``ffmpeg`` is
        available we split the image into its cue tracks in the private temp
        tree; the normal discovery/mapping pipeline then sees ordinary track
        files.  Without ffmpeg the old "unsupported cue" message remains.
        """

        if _which("ffmpeg") is None:
            return
        allowed_root = (
            content_path if content_path.is_dir() else content_path.parent
        )
        if content_path.is_file():
            cues = [content_path] if content_path.suffix.lower() == ".cue" else []
        else:
            try:
                cues = sorted(
                    path
                    for path in content_path.rglob("*")
                    if path.is_file() and path.suffix.lower() == ".cue"
                )
            except OSError as error:
                self.errors.append(f"cannot read {content_path}: {error}")
                return
        for cue in cues:
            if cue.is_symlink():
                self.errors.append(f"unsafe symlink: {cue}")
                continue
            try:
                image = _cue_image(cue, allowed_root)
            except _ArchiveError as error:
                self.errors.append(f"unsafe cue: {cue.name}: {error}")
                self.cue_files.append(cue)
                continue
            if image is None or not image.exists():
                self.cue_files.append(cue)
                continue
            destination = self._root / f"cue-{self._counter}"
            self._counter += 1
            try:
                split = _split_cue_image(image, cue, destination)
            except Exception as error:  # noqa: BLE001 - optional extractor
                log.warning("could not split %s: %s", cue.name, error)
                split = None
            if not split:
                self.cue_files.append(cue)
                continue
            self._consumed_images.add(image.resolve())
            self._split_cues_done.add(cue.resolve())
            for path in split:
                self.files.append((path, origin or path))

    def _listed_targets(self, root: Path, files: Sequence[Any]) -> list[Path]:
        targets: list[Path] = []
        resolved_root = root.resolve()
        for item in files:
            if isinstance(item, (str, Path)):
                name: Any = item
            else:
                name = getattr(item, "name", item)
            if not isinstance(name, (str, Path)):
                continue
            raw = str(name).replace("\\", "/")
            if not raw or "\x00" in raw:
                self.errors.append("unsafe torrent file: empty name")
                continue
            if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
                self.errors.append(f"unsafe torrent file: {raw!r}")
                continue
            parts = [part for part in raw.split("/") if part not in ("", ".")]
            if any(part == ".." for part in parts) or not parts:
                self.errors.append(f"unsafe torrent file: {raw!r}")
                continue
            target = root.joinpath(*parts)
            resolved = target.resolve(strict=False)
            if resolved != resolved_root and resolved_root not in resolved.parents:
                self.errors.append(f"unsafe torrent file: {raw!r}")
                continue
            if target.exists():
                targets.append(target)
        return targets

    def _scan(self, path: Path, origin: Path) -> None:
        try:
            if path.is_symlink():
                self.errors.append(f"unsafe symlink: {path}")
                return
            if path.is_dir():
                self._walk(path, origin, 0)
                return
            if path.is_file():
                self._handle_file(path, origin, 0)
            else:
                self.errors.append(f"unsafe file type: {path}")
        except OSError as error:
            self.errors.append(f"cannot read {path}: {error}")

    def _walk(self, directory: Path, origin: Path, depth: int) -> None:
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError as error:
            self.errors.append(f"cannot read {directory}: {error}")
            return
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_symlink():
                    self.errors.append(f"unsafe symlink: {path}")
                    continue
                if entry.is_dir(follow_symlinks=False):
                    self._walk(path, origin, depth)
                elif entry.is_file(follow_symlinks=False):
                    self._handle_file(path, origin, depth)
                else:
                    self.errors.append(f"unsafe file type: {path}")
            except OSError as error:
                self.errors.append(f"cannot read {path}: {error}")

    def _handle_file(self, path: Path, origin: Path, depth: int) -> None:
        suffix = path.suffix.lower()
        if suffix in AUDIO_EXTENSIONS:
            if path.resolve() in self._consumed_images:
                return
            self.files.append((path, path if origin.is_dir() else origin))
        elif suffix == ".cue":
            if path.resolve() in self._split_cues_done:
                return
            # A cue with no usable image is remembered so an incompletely
            # mapped release can say why.
            self.cue_files.append(path)
        elif suffix in ARCHIVE_EXTENSIONS:
            self._extract(path, depth)
        elif suffix in _IGNORED_EXTENSIONS:
            return

    def _extract(self, path: Path, depth: int) -> None:
        if depth > self._options.max_archive_depth:
            self.errors.append(
                f"unsupported archive: {path.name}: nesting depth exceeds the cap"
            )
            return
        destination = self._root / f"archive-{self._counter}"
        self._counter += 1
        destination.mkdir(parents=True, exist_ok=False)
        before = self._budget
        try:
            suffix = path.suffix.lower()
            if suffix == ".zip":
                self._extract_zip(path, destination)
            elif suffix == ".rar":
                self._extract_rar(path, destination)
            elif suffix == ".7z":
                self._extract_7z(path, destination)
            else:
                return
        except _UnsupportedArchive as error:
            self._budget = before
            self.errors.append(f"unsupported archive: {path.name}: {error}")
            shutil.rmtree(destination, ignore_errors=True)
            return
        except _ArchiveError as error:
            self._budget = before
            self.errors.append(f"unsafe archive: {path.name}: {error}")
            shutil.rmtree(destination, ignore_errors=True)
            return
        except Exception as error:  # pragma: no cover - defensive boundary
            self._budget = before
            self.errors.append(f"unsafe archive: {path.name}: {error}")
            shutil.rmtree(destination, ignore_errors=True)
            return
        self._split_cues(destination, origin=path)
        self._walk(destination, path, depth + 1)

    def _check_and_extract(
        self,
        path: Path,
        destination: Path,
        sizes: Sequence[int],
        compressed: Sequence[int],
        entries: Sequence[tuple[str, int, int | None, Any]],
        opener: Any,
    ) -> None:
        total = _archive_limits(
            sizes,
            compressed,
            max_bytes=self._budget,
            max_ratio=self._options.max_archive_ratio,
            max_members=self._options.max_archive_members,
        )
        for name, size, mode, payload in entries:
            target = _member_target(destination, name, size, mode)
            if target is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with opener(payload) as source, target.open("wb") as handle:
                _copy_limited(source, handle, size)
        self._budget -= total

    def _extract_zip(self, path: Path, destination: Path) -> None:
        with zipfile.ZipFile(path) as archive:
            entries: list[tuple[str, int, int | None, Any]] = []
            for info in archive.infolist():
                if info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    raise _ArchiveError(
                        f"archive member is encrypted: {info.filename!r}"
                    )
                mode = (
                    (info.external_attr >> 16)
                    if info.create_system == 3 and info.external_attr
                    else None
                )
                entries.append((info.filename, info.file_size, mode, info))
            sizes = [item[1] for item in entries]
            compressed = [info.compress_size for info in archive.infolist() if not info.is_dir()]
            self._check_and_extract(
                path,
                destination,
                sizes,
                compressed,
                entries,
                archive.open,
            )

    def _extract_rar(self, path: Path, destination: Path) -> None:
        rarfile = _optional_module("rarfile")
        if rarfile is not None:
            try:
                archive = rarfile.RarFile(str(path))
                try:
                    infos = [
                        info for info in archive.infolist() if not info.is_dir()
                    ]
                    entries: list[tuple[str, int, int | None, Any]] = []
                    for info in infos:
                        mode = getattr(info, "mode", None)
                        if not isinstance(mode, int):
                            mode = None
                        entries.append(
                            (
                                info.filename,
                                int(getattr(info, "file_size", 0) or 0),
                                mode,
                                info,
                            )
                        )
                    sizes = [item[1] for item in entries]
                    compressed = [
                        int(getattr(info, "compress_size", 0) or 0)
                        for info in infos
                    ]
                    self._check_and_extract(
                        path,
                        destination,
                        sizes,
                        compressed,
                        entries,
                        archive.open,
                    )
                finally:
                    archive.close()
                return
            except (_ArchiveError, _UnsupportedArchive):
                raise
            except Exception as error:
                if not _looks_missing_tool(error):
                    raise _ArchiveError(str(error)) from error
                rarfile = None
        self._extract_external(path, destination, "rar")

    def _extract_7z(self, path: Path, destination: Path) -> None:
        py7zr = _optional_module("py7zr")
        if py7zr is not None:
            try:
                with py7zr.SevenZipFile(str(path), mode="r") as archive:
                    infos = archive.list()
                    entries: list[tuple[str, int, int | None, Any]] = []
                    for info in infos:
                        if getattr(info, "is_directory", False):
                            continue
                        if getattr(info, "is_symlink", False):
                            raise _ArchiveError(
                                f"archive member is a symlink: {info.filename!r}"
                            )
                        entries.append(
                            (
                                info.filename,
                                int(getattr(info, "uncompressed", 0) or 0),
                                None,
                                info,
                            )
                        )
                    sizes = [item[1] for item in entries]
                    compressed = [
                        int(getattr(info, "compressed", 0) or 0)
                        for info in infos
                    ]
                    total = _archive_limits(
                        sizes,
                        compressed,
                        max_bytes=self._budget,
                        max_ratio=self._options.max_archive_ratio,
                        max_members=self._options.max_archive_members,
                    )
                    for name, size, _mode, _info in entries:
                        _member_path(name, size)
                    for name, size, _mode, _info in entries:
                        _member_target(destination, name, size)
                    archive.extract(path=str(destination))
                extracted = _audit_extracted(destination)
                if extracted > total:
                    raise _ArchiveError("archive extracted more bytes than declared")
                self._budget -= extracted
                return
            except (_ArchiveError, _UnsupportedArchive):
                raise
            except Exception as error:
                if not _looks_missing_tool(error):
                    raise _ArchiveError(str(error)) from error
        self._extract_external(path, destination, "7z")

    def _extract_external(self, path: Path, destination: Path, kind: str) -> None:
        tool = self._external_tool(kind)
        if tool is None:
            raise _UnsupportedArchive("no extraction tool is installed")
        name = Path(tool).name
        compressed: Sequence[int]
        if name == "bsdtar":
            entries = self._list_bsdtar(tool, path)
            compressed = [path.stat().st_size]
        elif name in {"7z", "7za", "7zz"}:
            names, sizes, compressed = self._list_7z(tool, path)
            entries = [
                (member, size, None) for member, size in zip(names, sizes)
            ]
        elif name == "unrar":
            entries = self._list_unrar(tool, path)
            compressed = [path.stat().st_size]
        else:  # pragma: no cover - defensive
            raise _UnsupportedArchive(f"unsupported extraction tool: {name}")
        sizes = [entry[1] for entry in entries]
        _archive_limits(
            sizes,
            compressed,
            max_bytes=self._budget,
            max_ratio=self._options.max_archive_ratio,
            max_members=self._options.max_archive_members,
        )
        for member, size, mode in entries:
            _member_target(destination, member, size, mode)
        if name == "bsdtar":
            command = [tool, "-xf", str(path), "-C", str(destination), "--no-same-owner"]
        elif name in {"7z", "7za", "7zz"}:
            command = [tool, "x", "-y", f"-o{destination}", str(path)]
        else:
            command = [tool, "x", "-y", str(path), str(destination) + os.sep]
        self._run_extract(command, destination)
        extracted = _audit_extracted(destination)
        if extracted > self._budget:
            raise _ArchiveError("archive exceeds the extracted-size cap")
        declared = sum(sizes)
        if declared and extracted > declared:
            raise _ArchiveError("archive extracted more bytes than declared")
        self._budget -= extracted

    def _list_bsdtar(
        self, tool: str, path: Path
    ) -> list[tuple[str, int, int | None]]:
        output = self._run([tool, "-tvf", str(path)])
        entries, _unmatched = _parse_verbose_members(output)
        if entries:
            return entries
        # Tolerate minimal/fake tools that answer the listing request with
        # one bare member name per line.
        return [
            (line.strip(), 0, None)
            for line in output.splitlines()
            if line.strip()
        ]

    def _list_unrar(
        self, tool: str, path: Path
    ) -> list[tuple[str, int, int | None]]:
        output = self._run([tool, "lt", str(path)])
        entries, _unmatched = _parse_verbose_members(output)
        if entries:
            return entries
        entries = _parse_unrar_key_values(output)
        if entries:
            return entries
        return [
            (line.strip(), 0, None)
            for line in output.splitlines()
            if line.strip()
        ]

    def _run_extract(self, command: Sequence[str], destination: Path) -> None:
        """Run an external extractor while enforcing the remaining budget.

        Preflight listings can lie or be unavailable; monitoring the
        destination and killing the child as soon as it exceeds the budget
        keeps a decompression bomb from filling the disk first.
        """

        deadline = time.monotonic() + 120
        with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
            try:
                process = subprocess.Popen(
                    list(command),
                    stdout=stdout_file,
                    stderr=stderr_file,
                    shell=False,
                )
            except OSError as error:
                raise _UnsupportedArchive(str(error)) from error
            failure: BaseException | None = None
            try:
                while True:
                    try:
                        total = _audit_extracted(destination)
                        if total > self._budget:
                            failure = _ArchiveError(
                                "archive exceeds the extracted-size cap"
                            )
                            break
                    except _ArchiveError as error:
                        failure = error
                        break
                    except OSError:
                        pass
                    if process.poll() is not None:
                        break
                    if time.monotonic() > deadline:
                        failure = _ArchiveError(
                            f"{Path(command[0]).name} timed out"
                        )
                        break
                    time.sleep(0.005)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
            if failure is not None:
                raise failure
            stdout_file.seek(0)
            stderr_file.seek(0)
            stdout = stdout_file.read().decode("utf-8", "replace")
            stderr = stderr_file.read().decode("utf-8", "replace")
            if process.returncode != 0:
                message = (stderr or stdout).strip()
                if _looks_missing_tool(Exception(message)):
                    raise _UnsupportedArchive(message or "extraction tool failed")
                raise _ArchiveError(message or f"{Path(command[0]).name} failed")

    def _external_tool(self, kind: str) -> str | None:
        candidates = (
            ("unrar", "7z", "7za", "7zz", "bsdtar")
            if kind == "rar"
            else ("7z", "7za", "7zz", "bsdtar")
        )
        for name in candidates:
            found = _which(name)
            if found:
                return found
        return None

    @staticmethod
    def _run(command: Sequence[str]) -> str:
        try:
            result = subprocess.run(
                list(command),
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
                shell=False,
            )
        except OSError as error:
            raise _UnsupportedArchive(str(error)) from error
        if result.returncode != 0:
            message = (result.stderr or result.stdout or "").strip()
            if _looks_missing_tool(Exception(message)):
                raise _UnsupportedArchive(message or "extraction tool failed")
            raise _ArchiveError(message or f"{Path(command[0]).name} failed")
        return result.stdout

    @staticmethod
    def _list_7z(tool: str, path: Path) -> tuple[list[str], list[int], list[int]]:
        output = _Discovery._run([tool, "l", "-slt", str(path)])
        names: list[str] = []
        sizes: list[int] = []
        compressed: list[int] = []
        current: dict[str, str] = {}
        for line in output.splitlines() + [""]:
            if not line.strip():
                name = current.get("Path")
                if name and name != str(path):
                    names.append(name)
                    sizes.append(int(current.get("Size", "0") or 0))
                    compressed.append(int(current.get("Packed Size", "0") or 0))
                current = {}
                continue
            key, _, value = line.partition(" = ")
            if key:
                current[key.strip()] = value.strip()
        return names, sizes, compressed


# ---------------------------------------------------------------------------
# Library writer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Outcome:
    status: ImportStatus
    path: Path | None = None
    quality: Quality | None = None
    fell_back: bool = False
    reason: str | None = None
    source: Path | None = None


class LibraryImporter:
    def __init__(
        self,
        naming: Naming | None = None,
        *,
        lyrics: LyricsSource | None = None,
        source: ByteSource | None = None,
        options: ImportOptions | None = None,
    ) -> None:
        base = options or ImportOptions()
        self._options = replace(
            base,
            naming=naming or base.naming,
            lyrics=lyrics if lyrics is not None else base.lyrics,
            source=source if source is not None else base.source,
        )

    def import_completed(
        self,
        content_path: str | Path | Any,
        files: Sequence[Any] | None = None,
        occurrences: Sequence[WantedOccurrence | Track] | None = None,
        *,
        ceiling: Quality | None = None,
        quality: Quality | None = None,
        allow_better: bool | None = None,
        options: ImportOptions | None = None,
        wanted: Sequence[WantedOccurrence | Track] | None = None,
        file_list: Sequence[Any] | None = None,
    ) -> ImportReport:
        if quality is not None:
            ceiling = quality
        if files is None and file_list is not None:
            files = file_list
        if occurrences is None and wanted is not None:
            occurrences = wanted
        # A TorrentComplete is accepted for convenience; no import of the
        # qBittorrent module is needed here (and no cycle is introduced).
        completion = content_path
        if hasattr(completion, "content_path"):
            if files is None:
                files = getattr(completion, "files", None)
            content_path = getattr(completion, "content_path")
        content = Path(content_path)

        if occurrences is None and files is not None:
            if files and all(
                isinstance(item, (WantedOccurrence, Track)) for item in files
            ):
                occurrences = files  # type: ignore[assignment]
                files = None
        if occurrences is None:
            wanted_occurrences: list[WantedOccurrence] = []
        else:
            wanted_occurrences = [
                item
                if isinstance(item, WantedOccurrence)
                else WantedOccurrence.direct(item)
                for item in occurrences
            ]
        if not wanted_occurrences:
            return ImportReport()

        configured = self._options if options is None else options
        if ceiling is not None or allow_better is not None:
            configured = replace(
                configured,
                ceiling=configured.ceiling if ceiling is None else ceiling,
                allow_better=(
                    configured.allow_better
                    if allow_better is None
                    else allow_better
                ),
            )

        if configured.temp_dir is not None:
            configured.temp_dir.mkdir(parents=True, exist_ok=True)
        temp_root = Path(
            tempfile.mkdtemp(prefix="qobuz-import-", dir=configured.temp_dir)
        )
        try:
            return self._run(
                content, files, wanted_occurrences, configured, temp_root
            )
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    # Friendly aliases for callers that describe the operation differently.
    def import_tracks(self, *args: Any, **kwargs: Any) -> ImportReport:
        return self.import_completed(*args, **kwargs)

    import_torrent = import_tracks

    def _run(
        self,
        content: Path,
        files: Sequence[Any] | None,
        wanted: Sequence[WantedOccurrence],
        options: ImportOptions,
        temp_root: Path,
    ) -> ImportReport:
        discovery = _Discovery(temp_root, options)
        discovered = discovery.collect(content, files)
        candidates = [_candidate(path, origin) for path, origin in discovered]
        groups = _group_wanted(wanted)
        error_reason = discovery.errors[0] if discovery.errors else None
        if error_reason is None and discovery.cue_files:
            error_reason = (
                f"unsupported cue: {discovery.cue_files[0].name} "
                "(single-image FLAC splitting is not supported)"
            )
        assigned = _assign(
            groups,
            candidates,
            options.match_threshold,
            options.ambiguity_margin,
            error_reason,
        )
        resolved = {
            item.group.key: (
                _resolve_track(item.group.track, item.candidate)
                if item.candidate is not None
                else item.group.track
            )
            for item in assigned
        }
        multi_disc = any(
            (track.disc_number or 1) > 1 for track in resolved.values()
        )

        outcomes: dict[str, _Outcome] = {}
        used_files: list[Path] = []
        claimed: dict[Path, str] = {}
        source = options.source or HttpByteSource()
        for item in assigned:
            if options.cancel is not None and options.cancel():
                raise ImportCancelled("import cancelled between files")
            track = resolved[item.group.key]
            if item.candidate is None:
                reason = item.reason or "missing track"
                status = (
                    ImportStatus.FAILED
                    if discovery.errors
                    or discovery.cue_files
                    or (item.reason or "").startswith("ambiguous")
                    else ImportStatus.MISSING
                )
                outcomes[item.group.key] = _Outcome(status, reason=reason)
                continue
            outcome = self._import_one(
                item.candidate,
                track,
                item.group.key,
                options,
                source,
                multi_disc,
                claimed,
                display_number=item.group.position,
            )
            outcomes[item.group.key] = outcome
            if outcome.status in (ImportStatus.IMPORTED, ImportStatus.SKIPPED):
                # Report the file the caller can still find: the archive when
                # the audio came out of one, otherwise the source audio file.
                used_files.append(item.candidate.origin)

        results: list[TrackImport] = []
        for occurrence in wanted:
            key = _group_key(occurrence.track)
            outcome = outcomes.get(key)
            if outcome is None:
                outcome = _Outcome(
                    ImportStatus.MISSING, reason="missing track (not mapped)"
                )
            results.append(
                TrackImport(
                    occurrence_key=occurrence.key,
                    track=occurrence.track,
                    status=outcome.status,
                    path=outcome.path,
                    quality=outcome.quality,
                    fell_back=outcome.fell_back,
                    reason=outcome.reason,
                    source=outcome.source,
                )
            )
        unique_used = tuple(dict.fromkeys(used_files))
        return ImportReport(
            tracks=tuple(results),
            used_files=unique_used,
            errors=tuple(discovery.errors),
        )

    def _import_one(
        self,
        candidate: _Candidate,
        track: Track,
        key: str,
        options: ImportOptions,
        source: ByteSource,
        multi_disc: bool,
        claimed: dict[Path, str],
        *,
        display_number: int | None = None,
    ) -> _Outcome:
        if candidate.corrupt_reason is not None:
            return _Outcome(
                ImportStatus.FAILED,
                reason=candidate.corrupt_reason,
                source=candidate.path,
            )
        info = candidate.info
        if info is None or info.quality is None:
            return _Outcome(
                ImportStatus.FAILED,
                reason="corrupt audio: unknown audio format",
                source=candidate.path,
            )
        if info.quality > options.ceiling and not options.allow_better:
            return _Outcome(
                ImportStatus.FAILED,
                reason="only above quality ceiling (needs --allow-better)",
                quality=info.quality,
                source=candidate.path,
            )

        extension = ".flac" if info.format == "flac" else ".mp3"
        if display_number is not None:
            # A playlist entry keeps its playlist position in the filename;
            # its tags still describe the recording on the source album.
            naming = options.naming
            naming_track = replace(
                track, track_number=display_number, disc_number=None
            )
        else:
            naming = _multi_disc_naming(options.naming, multi_disc)
            naming_track = track
        path = naming.path_for(naming_track, extension=extension)
        path = _claim_path(path, key, claimed)
        fell_back = info.quality < options.ceiling

        if path.exists():
            try:
                existing = _probe(path)
            except _AudioError:
                existing = None
            if existing is not None and _same_audio(info, existing):
                self._write_lyrics(track, path, options)
                return _Outcome(
                    ImportStatus.SKIPPED,
                    path=path,
                    quality=info.quality,
                    fell_back=fell_back,
                    source=candidate.path,
                )
            # A different file already occupies the name.  Replacing it is
            # safe only when the new audio is strictly better: this is the
            # upgrade path (a CD copy replaced by the hi-res one), not a
            # silent overwrite of better audio with worse.
            upgrade = existing is not None and _strictly_better(info, existing)
            if not upgrade:
                return _Outcome(
                    ImportStatus.FAILED,
                    path=path,
                    quality=info.quality,
                    fell_back=fell_back,
                    reason=(
                        "refusing to overwrite a different existing file:"
                        f" {path}"
                    ),
                    source=candidate.path,
                )

        partial = path.with_name(path.name + ".part")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(candidate.path, partial)
            if partial.stat().st_size != candidate.path.stat().st_size:
                raise OSError("copy was incomplete")
            _probe(partial)
            tag_track = _tag_track(track, candidate)
            if display_number is not None:
                # ``track_total`` on a playlist entry is the playlist
                # length, used only to size the filename number.  It is
                # not the album's track total and must not be tagged.
                tag_track = replace(tag_track, track_total=None)
            # A tagging failure must not leave the source's dirty tags in
            # the library; the outer handler discards the partial file.
            tags.apply(
                partial,
                tag_track,
                tag_track.cover_url,
                source,
                audio_format=extension,
            )
            os.replace(partial, path)
            self._write_lyrics(track, path, options)
            return _Outcome(
                ImportStatus.IMPORTED,
                path=path,
                quality=info.quality,
                fell_back=fell_back,
                source=candidate.path,
            )
        except Exception as error:
            partial.unlink(missing_ok=True)
            return _Outcome(
                ImportStatus.FAILED,
                path=None,
                quality=info.quality,
                fell_back=fell_back,
                reason=f"import failed: {error}",
                source=candidate.path,
            )

    @staticmethod
    def _write_lyrics(
        track: Track, path: Path, options: ImportOptions
    ) -> bool:
        if options.lyrics is None:
            return False
        try:
            text = options.lyrics.lrc(track)
        except Exception:
            return False
        if not text:
            return False
        sidecar = path.with_suffix(".lrc")
        partial = sidecar.with_name(sidecar.name + ".part")
        try:
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            partial.write_text(text, encoding="utf-8")
            os.replace(partial, sidecar)
        except OSError as error:
            log.warning("lyrics skipped for %s: %s", track.title, error)
            partial.unlink(missing_ok=True)
            return False
        return True


def _multi_disc_naming(naming: Naming, multi_disc: bool) -> Naming:
    if not multi_disc:
        return naming
    if "{disc}" in naming.filename_template or "{disc}" in naming.directory_template:
        return naming
    return Naming(
        naming.directory_template,
        "{disc}-" + naming.filename_template,
        root=naming.root,
    )


def _claim_path(path: Path, key: str, claimed: dict[Path, str]) -> Path:
    owner = claimed.get(path)
    if owner is None or owner == key:
        claimed[path] = key
        return path
    stem = path.stem
    suffix = path.suffix
    for number in range(2, 1000):
        alternative = path.with_name(f"{stem} ({number}){suffix}")
        owner = claimed.get(alternative)
        if owner is None or owner == key:
            claimed[alternative] = key
            return alternative
    raise RuntimeError(f"cannot find a free path for {path}")


__all__ = [
    "AUDIO_EXTENSIONS",
    "ImportOptions",
    "ImportReport",
    "ImportStatus",
    "Importer",
    "LibraryImporter",
    "TrackImport",
    "classify_flac",
    "classify_mp3",
]
