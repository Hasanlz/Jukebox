"""Normalized intake results.

An intake item is one URL's answer: the metadata object the URL named, every
track it expanded to, and — for an artist — the album provenance the planner
needs.  Failures are values, not exceptions, so one bad URL can never abort a
mixed invocation.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from qobuz_downloader.domain import Album, Artist, Playlist, Track

METADATA_ERROR = "metadata error"


@dataclass(frozen=True, slots=True)
class AlbumTracks:
    """One album inside an artist expansion, with its own track list."""

    album: Album
    tracks: list[Track] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class IntakeItem:
    """One successfully resolved URL."""

    url: str
    platform: str
    kind: str
    native_id: str
    metadata: Track | Album | Artist | Playlist
    tracks: list[Track] = field(default_factory=list)
    albums: list[AlbumTracks] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class IntakeFailure:
    """One URL or one artist album that could not be read."""

    url: str
    reason: str = METADATA_ERROR
    detail: str | None = None
    platform: str | None = None
    kind: str | None = None
    native_id: str | None = None


@dataclass(frozen=True, slots=True)
class IntakeResult:
    """Everything a mixed invocation resolved, plus its explicit failures."""

    items: list[IntakeItem] = field(default_factory=list)
    failures: list[IntakeFailure] = field(default_factory=list)

    @property
    def tracks(self) -> list[Track]:
        """Every track in URL order, with playlist duplicates preserved."""
        return [track for item in self.items for track in item.tracks]

    @property
    def metadata(self) -> list[Track | Album | Artist | Playlist]:
        """The metadata object each resolved URL named, in URL order."""
        return [item.metadata for item in self.items]

    @property
    def ok(self) -> bool:
        return not self.failures
