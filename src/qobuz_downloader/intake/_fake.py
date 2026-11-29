"""A configurable in-memory metadata adapter for tests and offline harnesses.

It implements :class:`MetadataPlatform` exactly like a real adapter would,
records every call the router makes, and can raise a configured error for one
method/id pair — enough to prove mixed-URL failure isolation and per-album
artist tolerance without a network.
"""

from __future__ import annotations

from qobuz_downloader.domain import Album, Artist, Playlist, Track
from qobuz_downloader.intake._urls import parse_url


class FakePlatform:
    def __init__(
        self,
        name: str,
        *,
        tracks: dict[str, Track] | None = None,
        albums: dict[str, Album] | None = None,
        album_tracks: dict[str, list[Track]] | None = None,
        artists: dict[str, Artist] | None = None,
        artist_albums: dict[str, list[Album]] | None = None,
        artist_tracks: dict[str, list[Track]] | None = None,
        playlists: dict[str, Playlist] | None = None,
        playlist_tracks: dict[str, list[Track]] | None = None,
        covers: dict[str, str] | None = None,
        errors: dict[tuple[str, str], Exception] | None = None,
    ) -> None:
        self.name = name
        self._tracks = tracks or {}
        self._albums = albums or {}
        self._album_tracks = album_tracks or {}
        self._artists = artists or {}
        self._artist_albums = artist_albums or {}
        self._artist_tracks = artist_tracks or {}
        self._playlists = playlists or {}
        self._playlist_tracks = playlist_tracks or {}
        self._covers = covers or {}
        self._errors = errors or {}
        self.calls: list[tuple[str, str]] = []

    def parse_url(self, url: str) -> tuple[str, str]:
        target = parse_url(url)
        if target.platform != self.name:
            raise ValueError(f"not a {self.name} URL: {url}")
        return target.kind, target.native_id

    def _call(self, method: str, native_id: str) -> None:
        self.calls.append((method, native_id))
        error = self._errors.get((method, native_id))
        if error is not None:
            raise error

    def track(self, native_id: str) -> Track:
        self._call("track", native_id)
        return self._tracks[native_id]

    def album(self, native_id: str) -> Album:
        self._call("album", native_id)
        return self._albums[native_id]

    def album_tracks(self, native_id: str) -> list[Track]:
        self._call("album_tracks", native_id)
        return list(self._album_tracks[native_id])

    def artist(self, native_id: str) -> Artist:
        self._call("artist", native_id)
        return self._artists[native_id]

    def artist_albums(self, native_id: str) -> list[Album]:
        self._call("artist_albums", native_id)
        return list(self._artist_albums[native_id])

    def artist_tracks(self, native_id: str) -> list[Track]:
        self._call("artist_tracks", native_id)
        return list(self._artist_tracks[native_id])

    def playlist(self, native_id: str) -> Playlist:
        self._call("playlist", native_id)
        return self._playlists[native_id]

    def playlist_tracks(self, native_id: str) -> list[Track]:
        self._call("playlist_tracks", native_id)
        return list(self._playlist_tracks[native_id])

    def cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        key = item.native_id or item.id
        self._call("cover_url", key)
        return self._covers.get(key)
