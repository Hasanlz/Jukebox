from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class Quality(IntEnum):
    LOSSY = 0
    CD = 1
    HIRES_96 = 2
    HIRES_192 = 3


@dataclass(frozen=True, slots=True)
class Track:
    id: str
    title: str
    artist: str
    # A playlist entry may have no album metadata at all; ``None`` is the
    # missing value, never an empty string that would group with other
    # album-less tracks.
    album: str | None = None
    track_number: int | None = None
    duration_seconds: int | None = None
    collection: str | None = None
    track_total: int | None = None
    # The album's own artist, when it differs from `artist` — the signature of
    # a compilation or soundtrack cut, whose credit names the collection
    # rather than the performer.
    album_artist: str | None = None
    # Provenance for the torrent intake: which metadata platform produced the
    # track and its native identifier there. Both stay optional so an adapter
    # that only knows a title can still construct a track.
    platform: str | None = None
    native_id: str | None = None
    # Fields the torrent matcher needs beyond what streaming ever used.
    year: int | None = None
    disc_number: int | None = None
    isrc: str | None = None
    cover_url: str | None = None
    #: Other albums that carry this same recording (a compilation, a
    #: soundtrack, a "greatest hits").  A single track may only exist in a
    #: pack for one of these, so the matcher considers them as pack sources.
    alternate_albums: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Album:
    id: str
    title: str
    artist: str
    tracks_count: int | None = None
    year: int | None = None
    album_artist: str | None = None
    release_type: str | None = None
    cover_url: str | None = None
    platform: str | None = None
    native_id: str | None = None
    # An intake adapter may return the album's tracks on the album object
    # instead of exposing a separate ``album_tracks`` call.  Adapters that
    # need a second request leave it empty.
    tracks: tuple[Track, ...] = ()


@dataclass(frozen=True, slots=True)
class Artist:
    id: str
    name: str
    platform: str | None = None
    native_id: str | None = None
    url: str | None = None


@dataclass(frozen=True, slots=True)
class Playlist:
    id: str
    title: str
    platform: str | None = None
    native_id: str | None = None
    url: str | None = None
    track_count: int | None = None


type Item = Track | Album | Artist | Playlist


@dataclass(frozen=True, slots=True)
class Release:
    """One torrent candidate returned by a Torznab indexer.

    Quality is the pre-download classification from the release name; the
    importer may later find the bytes disagree and classify by the actual
    audio. ``parsed`` carries whatever the release-name parser extracted
    (edition, media, bit depth, ...) without coupling this value object to
    the parser module.
    """

    title: str
    indexer: str | None = None
    guid: str | None = None
    info_hash: str | None = None
    magnet_url: str | None = None
    torrent_url: str | None = None
    size: int | None = None
    seeders: int | None = None
    peers: int | None = None
    categories: tuple[str, ...] = ()
    publish_date: str | None = None
    quality: Quality | None = None
    parsed: dict[str, Any] = field(default_factory=dict)
    # The untouched tracker-provided title, when the parsed title differs.
    raw_title: str | None = None


def renumber(
    tracks: Iterable[Track], collection: str | None = None
) -> list[Track]:
    """Replace each track's album track number with its position in the list.

    Used when the source is a playlist: the number reflects where the track
    sits in the playlist, not where it sits on its original album.
    ``collection`` overrides each track's collection (the playlist name).
    """
    tracks = list(tracks)
    total = len(tracks)
    return [
        Track(
            id=track.id,
            title=track.title,
            artist=track.artist,
            album=track.album,
            track_number=position,
            duration_seconds=track.duration_seconds,
            collection=collection or track.collection,
            track_total=total,
            album_artist=track.album_artist,
            platform=track.platform,
            native_id=track.native_id,
            year=track.year,
            disc_number=track.disc_number,
            isrc=track.isrc,
            cover_url=track.cover_url,
            alternate_albums=track.alternate_albums,
        )
        for position, track in enumerate(tracks, start=1)
    ]
