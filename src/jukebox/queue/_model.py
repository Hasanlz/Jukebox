"""Acquisition-store value objects and identity helpers (queue schema v2).

A torrent run needs more than "one row per downloaded track":

* an **acquisition** is the unit searched and downloaded (an album pack or a
  single track),
* a **wanted occurrence** is one requested position inside an album, a
  playlist, an artist expansion or a direct track URL, and
* a **candidate** is a release seen for an acquisition, and
* a **torrent record** is a qBittorrent hash attached to an acquisition.

Keeping the identity rules here — rather than in the SQLite and in-memory
implementations — is what makes their behaviour identical.  The queue stores
release identity only; HTTP clients live in ``torrent/``.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from jukebox.domain import Quality, Release, Track


class State(StrEnum):
    """Lifecycle shared by acquisitions and wanted occurrences."""

    PENDING = "pending"
    SEARCHING = "searching"
    DOWNLOADING = "downloading"
    IMPORTING = "importing"
    COMPLETE = "complete"
    FAILED = "failed"
    UNMATCHED = "unmatched"


class OccurrenceKind(StrEnum):
    TRACK = "track"
    ALBUM_TRACK = "album_track"
    PLAYLIST_ENTRY = "playlist_entry"


def normalize_text(value: str) -> str:
    """Fold unicode and punctuation so two spellings of a name can group."""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    folded = "".join(ch if ch.isalnum() else " " for ch in stripped)
    return " ".join(folded.split())


def direct_key(platform: str, native_id: str) -> str:
    return f"track:{platform}:{native_id}"


def album_key(
    platform: str,
    album_id: str,
    disc: int | None,
    track_number: int | None,
    *,
    disambiguator: str | None = None,
) -> str:
    key = f"album:{platform}:{album_id}:{disc or 1}:{track_number}"
    if disambiguator:
        key = f"{key}:{disambiguator}"
    return key


def playlist_key(
    platform: str, playlist_id: str, track_id: str, ordinal: int
) -> str:
    return f"playlist:{platform}:{playlist_id}:{track_id}:{ordinal}"


def grouping_key(track: Track) -> str | None:
    """The album grouping key, or ``None`` when the track has no album.

    Year is deliberately not part of the key: platforms frequently omit it
    and including it would split one album into two acquisitions. The year
    still travels on the acquisition as an attribute.
    """
    album = (track.album or "").strip()
    if not album:
        return None
    artist = track.album_artist or track.artist
    return f"{normalize_text(artist)}|{normalize_text(album)}"


def acquisition_id(key: str) -> str:
    return "acq_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def release_to_dict(release: Release | None) -> dict[str, Any] | None:
    if release is None:
        return None
    return {
        "title": release.title,
        "indexer": release.indexer,
        "guid": release.guid,
        "info_hash": release.info_hash,
        "magnet_url": release.magnet_url,
        "torrent_url": release.torrent_url,
        "size": release.size,
        "seeders": release.seeders,
        "peers": release.peers,
        "categories": list(release.categories),
        "publish_date": release.publish_date,
        "quality": None if release.quality is None else int(release.quality),
        "parsed": release.parsed,
        "raw_title": release.raw_title,
    }


def release_from_dict(payload: dict[str, Any] | None) -> Release | None:
    if payload is None:
        return None
    raw_quality = payload.get("quality")
    return Release(
        title=payload["title"],
        indexer=payload.get("indexer"),
        guid=payload.get("guid"),
        info_hash=payload.get("info_hash"),
        magnet_url=payload.get("magnet_url"),
        torrent_url=payload.get("torrent_url"),
        size=payload.get("size"),
        seeders=payload.get("seeders"),
        peers=payload.get("peers"),
        categories=tuple(payload.get("categories") or ()),
        publish_date=payload.get("publish_date"),
        quality=None if raw_quality is None else Quality(raw_quality),
        parsed=dict(payload.get("parsed") or {}),
        raw_title=payload.get("raw_title"),
    )


def release_identity(release: Release) -> str:
    """Stable key for deduplicating candidates within one acquisition.

    The Torznab ``torrent_url`` is *not* stable: Prowlarr mints a fresh
    download token on every search, so using it as the identity reset a
    candidate's attempt count each run and a dead release was selected
    forever.  Prefer the info hash, then the magnet, then the tracker GUID.
    """

    return (
        release.info_hash
        or release.magnet_url
        or release.guid
        or release.torrent_url
        or f"{release.indexer or ''}|{release.title}"
    )


@dataclass(frozen=True, slots=True)
class WantedOccurrence:
    """One requested position, keyed independently of playlist order."""

    key: str
    kind: OccurrenceKind
    platform: str
    native_id: str
    track: Track
    album_group: str | None = None
    acquisition_id: str | None = None
    collection: str | None = None
    position: int | None = None
    source_url: str | None = None
    status: State = State.PENDING
    imported_path: str | None = None
    reason: str | None = None
    satisfied_by: str | None = None

    @classmethod
    def direct(cls, track: Track, *, source_url: str | None = None) -> "WantedOccurrence":
        platform = track.platform or "qobuz"
        native = track.native_id or track.id
        key = direct_key(platform, native)
        group = grouping_key(track)
        return cls(
            key=key,
            kind=OccurrenceKind.TRACK,
            platform=platform,
            native_id=native,
            track=track,
            album_group=group,
            acquisition_id=acquisition_id(group or key),
            collection=track.collection,
            source_url=source_url,
        )

    @classmethod
    def album_track(
        cls,
        track: Track,
        *,
        album_native_id: str,
        album_title: str | None = None,
        source_url: str | None = None,
        disambiguator: str | None = None,
    ) -> "WantedOccurrence":
        platform = track.platform or "qobuz"
        disc = track.disc_number or 1
        number = track.track_number
        if disambiguator is None and (
            number is None or track.disc_number is None
        ):
            # Missing numbering cannot identify a position on its own.
            # Include the track's native identity so distinct tracks with no
            # number (or a missing disc on a multi-disc release) stay
            # distinct while normally numbered keys keep their old form.
            disambiguator = track.native_id or track.id
        key = album_key(
            platform,
            album_native_id,
            disc,
            number,
            disambiguator=disambiguator,
        )
        group = grouping_key(track)
        return cls(
            key=key,
            kind=OccurrenceKind.ALBUM_TRACK,
            platform=platform,
            native_id=track.native_id or track.id,
            track=track,
            album_group=group,
            acquisition_id=acquisition_id(group or key),
            collection=album_title,
            position=number,
            source_url=source_url,
        )

    @classmethod
    def playlist_entry(
        cls,
        track: Track,
        *,
        playlist_native_id: str,
        ordinal: int,
        playlist_title: str | None = None,
        source_url: str | None = None,
    ) -> "WantedOccurrence":
        platform = track.platform or "qobuz"
        native = track.native_id or track.id
        key = playlist_key(platform, playlist_native_id, native, ordinal)
        group = grouping_key(track)
        return cls(
            key=key,
            kind=OccurrenceKind.PLAYLIST_ENTRY,
            platform=platform,
            native_id=native,
            track=track,
            album_group=group,
            acquisition_id=acquisition_id(group or key),
            collection=playlist_title,
            position=ordinal,
            source_url=source_url,
        )

    def grouped(self) -> "WantedOccurrence":
        """Attach the deterministic album group and acquisition id for this track.

        Recomputing from ``self.track`` matters after enrichment changes the
        track's album/artist metadata on an already-built occurrence.
        """
        group = grouping_key(self.track)
        key = group or self.key
        return _replace(self, album_group=group, acquisition_id=acquisition_id(key))


@dataclass(frozen=True, slots=True)
class Acquisition:
    id: str
    key: str
    title: str
    artist: str
    kind: str  # "album" or "track"
    album: str | None = None
    year: int | None = None
    platform: str | None = None
    native_id: str | None = None
    state: State = State.PENDING
    attempts: int = 0
    selected: Release | None = None
    reason: str | None = None
    #: Albums other than ``album`` that carry the wanted recording.
    alternate_albums: tuple[str, ...] = ()

    @classmethod
    def for_occurrence(
        cls,
        occurrence: WantedOccurrence,
        *,
        kind: str | None = None,
    ) -> "Acquisition":
        track = occurrence.track
        key = occurrence.album_group or occurrence.key
        return cls(
            id=acquisition_id(key),
            key=key,
            title=track.album or track.title,
            artist=track.album_artist or track.artist,
            kind=kind or ("album" if occurrence.album_group else "track"),
            album=track.album,
            year=track.year,
            platform=occurrence.platform,
            native_id=occurrence.native_id,
            alternate_albums=tuple(track.alternate_albums or ()),
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    acquisition_id: str
    release: Release
    score: float = 0.0
    selected: bool = False
    reason: str | None = None
    attempts: int = 0

    @property
    def identity(self) -> str:
        return release_identity(self.release)


@dataclass(frozen=True, slots=True)
class TorrentRecord:
    info_hash: str
    acquisition_id: str
    save_path: str
    state: str = "queued"
    content_path: str | None = None
    progress: float | None = None
    name: str | None = None
    error: str | None = None
    added_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, slots=True)
class OccurrenceReport:
    added: list[WantedOccurrence] = field(default_factory=list)
    skipped: list[WantedOccurrence] = field(default_factory=list)


def _replace(occurrence: WantedOccurrence, **changes: Any) -> WantedOccurrence:
    from dataclasses import replace

    return replace(occurrence, **changes)
