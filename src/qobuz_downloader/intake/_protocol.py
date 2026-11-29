"""The contract every metadata platform adapter implements.

Intake reads metadata only.  An adapter never streams audio, never asks for
a login and never inspects a subscription: it turns a native id into the
domain value objects the planner understands.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from qobuz_downloader.domain import Album, Artist, Playlist, Track


@runtime_checkable
class MetadataPlatform(Protocol):
    """One metadata source: Spotify, Qobuz, Deezer or Tidal."""

    name: str

    def parse_url(self, url: str) -> tuple[str, str]:
        """Return ``(kind, native_id)`` for one of this platform's URLs."""
        ...

    def track(self, native_id: str) -> Track:
        """A single track with album, artist and position metadata."""
        ...

    def album(self, native_id: str) -> Album:
        """Album metadata, without its tracks."""
        ...

    def album_tracks(self, native_id: str) -> list[Track]:
        """Every track on an album, in platform order."""
        ...

    def artist(self, native_id: str) -> Artist:
        """Artist metadata."""
        ...

    def artist_albums(self, native_id: str) -> list[Album]:
        """Every album the platform advertises, in platform order."""
        ...

    def artist_tracks(self, native_id: str) -> list[Track]:
        """All tracks across an artist's albums, for adapters that can do it
        in one request.  The router still resolves album-by-album so one
        broken album does not abort the artist."""
        ...

    def playlist(self, native_id: str) -> Playlist:
        """Playlist metadata."""
        ...

    def playlist_tracks(self, native_id: str) -> list[Track]:
        """Playlist entries in playlist order, duplicates included."""
        ...

    def cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        """The best cover URL the platform exposes for an item, if any."""
        ...
