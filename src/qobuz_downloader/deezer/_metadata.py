"""Deezer metadata from the public API only.

This adapter turns a Deezer track, album, artist or playlist id into the
domain objects the torrent intake router understands.  It talks to
``https://api.deezer.com`` exclusively: no account cookie, no private web
session, no login and no media URL or decryption.  Streaming stays in
:mod:`deezer.live` for the old CLI/TUI and is never imported here.

The public API's shapes are deliberately tolerated rather than assumed:
album and playlist payloads embed the first page of tracks under
``tracks.data``, follow-up pages are bare ``data`` payloads, and an artist's
albums are a separate paged collection.  :mod:`deezer._pagination` owns the
25-item page walk shared with the streaming client.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from qobuz_downloader.deezer._pagination import edge_items, page_items
from qobuz_downloader.domain import Album, Artist, Playlist, Track
from qobuz_downloader.intake._urls import parse_url

_API = "https://api.deezer.com"

_COVER_KEYS = ("cover_xl", "cover_big", "cover_medium", "cover", "cover_small")
_PICTURE_KEYS = (
    "picture_xl",
    "picture_big",
    "picture_medium",
    "picture",
    "picture_small",
)


class DeezerMetadataError(RuntimeError):
    """A public metadata response that cannot name the requested item."""


def _optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _release_year(value: Any) -> int | None:
    """The year part of a Deezer ``release_date`` (``YYYY-MM-DD``)."""
    text = _optional_text(value)
    if text is None or len(text) < 4:
        return None
    year = text[:4]
    if not year.isdigit():
        return None
    number = int(year)
    return number or None


def _artist_name(payload: Mapping[str, Any]) -> str | None:
    artist = payload.get("artist")
    if isinstance(artist, Mapping):
        return _optional_text(artist.get("name"))
    return _optional_text(artist)


def _cover(payload: Mapping[str, Any]) -> str | None:
    for key in _COVER_KEYS + _PICTURE_KEYS:
        value = _optional_text(payload.get(key))
        if value is not None:
            return value
    return None


def _embedded_edge_total(payload: Mapping[str, Any]) -> int | None:
    """The count inside an album/playlist's embedded ``tracks`` edge."""
    edge = payload.get("tracks")
    if not isinstance(edge, Mapping):
        return None
    return _as_int(edge.get("total"))


def _error_label(path: str) -> str:
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 2 and parts[0] in {"track", "album", "artist", "playlist"}:
        return f"deezer {parts[0]} {parts[1]}"
    return f"deezer {path}"


def _raise_for_payload(payload: Any, path: str) -> None:
    if not isinstance(payload, Mapping):
        raise DeezerMetadataError(f"{_error_label(path)}: unexpected payload")
    error = payload.get("error")
    if not isinstance(error, Mapping):
        return
    code = error.get("code")
    message = _optional_text(error.get("message")) or "metadata error"
    suffix = f" ({code})" if code is not None else ""
    raise DeezerMetadataError(f"{_error_label(path)}: {message}{suffix}")


class DeezerMetadata:
    """Metadata-only Deezer adapter for :class:`MetadataPlatform`.

    Pass a client for tests or connection reuse; otherwise a small default
    client is created.  Every payload is cached per ``(path, page)`` for the
    life of the adapter, so the router's ``album()`` + ``album_tracks()``
    pair reads the album once.
    """

    name = "deezer"

    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(timeout=30.0, follow_redirects=True)
        self._cache: dict[tuple[str, int], Mapping[str, Any]] = {}

    def parse_url(self, url: str) -> tuple[str, str]:
        target = parse_url(url)
        if target.platform != self.name:
            raise ValueError(f"not a deezer URL: {url}")
        return target.kind, target.native_id

    # -- transport -------------------------------------------------------

    def _fetch(self, path: str, index: int = 0) -> Mapping[str, Any]:
        key = (path, index)
        if key in self._cache:
            return self._cache[key]

        params = {"index": index} if index else None
        response = self._http.get(f"{_API}/{path}", params=params)
        if response.status_code == 404:
            raise DeezerMetadataError(
                f"{_error_label(path)} not found (HTTP 404)"
            )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise DeezerMetadataError(
                f"{_error_label(path)}: HTTP {response.status_code}"
            ) from error

        payload = response.json()
        _raise_for_payload(payload, path)
        self._cache[key] = payload
        return payload

    # -- value objects ---------------------------------------------------

    def _track(
        self,
        payload: Mapping[str, Any],
        *,
        album: Album | None = None,
        collection: str | None = None,
    ) -> Track:
        nested = payload.get("album")
        nested_album = nested if isinstance(nested, Mapping) else {}

        album_title = album.title if album is not None else _optional_text(
            nested_album.get("title")
        )
        album_artist: str | None = None
        if album is not None:
            album_artist = _optional_text(album.album_artist) or _optional_text(
                album.artist
            )
        else:
            album_artist = _artist_name(nested_album)

        year = album.year if album is not None else _release_year(
            nested_album.get("release_date")
        )
        cover = (album.cover_url if album is not None else None) or _cover(
            nested_album
        )
        track_total = (
            album.tracks_count if album is not None else _as_int(
                nested_album.get("nb_tracks")
            )
        )

        native_id = _as_int(payload.get("id"))
        return Track(
            id=str(native_id) if native_id is not None else "",
            title=_optional_text(payload.get("title")) or "",
            artist=_artist_name(payload) or "",
            album=album_title,
            track_number=_as_int(
                payload.get("track_position")
                if payload.get("track_position") is not None
                else payload.get("position")
            ),
            duration_seconds=_as_int(payload.get("duration")),
            collection=collection or album_title,
            track_total=track_total,
            album_artist=album_artist,
            platform=self.name,
            native_id=str(native_id) if native_id is not None else None,
            year=year,
            disc_number=_as_int(
                payload.get("disk_number")
                if payload.get("disk_number") is not None
                else payload.get("disc_number")
            ),
            isrc=_optional_text(payload.get("isrc")),
            cover_url=cover,
        )

    def _album(self, payload: Mapping[str, Any]) -> Album:
        native_id = _as_int(payload.get("id"))
        artist = _artist_name(payload) or ""
        tracks_count = _as_int(payload.get("nb_tracks"))
        if tracks_count is None:
            tracks_count = _embedded_edge_total(payload)
        return Album(
            id=str(native_id) if native_id is not None else "",
            title=_optional_text(payload.get("title")) or "",
            artist=artist,
            tracks_count=tracks_count,
            year=_release_year(payload.get("release_date")),
            album_artist=artist or None,
            release_type=_optional_text(payload.get("record_type")),
            cover_url=_cover(payload),
            platform=self.name,
            native_id=str(native_id) if native_id is not None else None,
        )

    def _playlist(self, payload: Mapping[str, Any], native_id: str) -> Playlist:
        resolved_id = _as_int(payload.get("id"))
        resolved = str(resolved_id) if resolved_id is not None else native_id
        track_count = _as_int(payload.get("nb_tracks"))
        if track_count is None:
            track_count = _embedded_edge_total(payload)
        return Playlist(
            id=resolved,
            title=_optional_text(payload.get("title")) or "",
            platform=self.name,
            native_id=resolved,
            url=_optional_text(payload.get("link"))
            or f"https://www.deezer.com/playlist/{native_id}",
            track_count=track_count,
        )

    # -- MetadataPlatform ------------------------------------------------

    def track(self, native_id: str) -> Track:
        return self._track(self._fetch(f"track/{native_id}"))

    def album(self, native_id: str) -> Album:
        return self._album(self._fetch(f"album/{native_id}"))

    def album_tracks(self, native_id: str) -> list[Track]:
        payload = self._fetch(f"album/{native_id}")
        album = self._album(payload)
        items = edge_items(
            payload,
            f"album/{native_id}/tracks",
            self._fetch,
            total_hint=album.tracks_count,
        )
        return [
            self._track(item, album=album, collection=album.title)
            for item in items
        ]

    def artist(self, native_id: str) -> Artist:
        payload = self._fetch(f"artist/{native_id}")
        resolved = _as_int(payload.get("id"))
        resolved_id = str(resolved) if resolved is not None else native_id
        return Artist(
            id=resolved_id,
            name=_optional_text(payload.get("name")) or "",
            platform=self.name,
            native_id=resolved_id,
            url=_optional_text(payload.get("link"))
            or f"https://www.deezer.com/artist/{native_id}",
        )

    def artist_albums(self, native_id: str) -> list[Album]:
        items = page_items(self._fetch, f"artist/{native_id}/albums")
        return [self._album(item) for item in items]

    def artist_tracks(self, native_id: str) -> list[Track]:
        return [
            track
            for album in self.artist_albums(native_id)
            for track in self.album_tracks(album.native_id or album.id)
        ]

    def playlist(self, native_id: str) -> Playlist:
        return self._playlist(
            self._fetch(f"playlist/{native_id}"), native_id
        )

    def playlist_tracks(self, native_id: str) -> list[Track]:
        payload = self._fetch(f"playlist/{native_id}")
        playlist = self._playlist(payload, native_id)
        items = edge_items(
            payload,
            f"playlist/{native_id}/tracks",
            self._fetch,
            total_hint=playlist.track_count,
        )
        # A list, not a set: playlist order and repeated entries survive.
        return [
            self._track(item, collection=playlist.title)
            for item in items
        ]

    def cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        return _optional_text(getattr(item, "cover_url", None))

    # -- catalog search (TUI search tab) ---------------------------------

    def _search(self, path: str, query: str, limit: int) -> Mapping[str, Any]:
        response = self._http.get(
            f"{_API}/{path}", params={"q": query, "limit": limit}
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise DeezerMetadataError(
                f"deezer search: HTTP {response.status_code}"
            ) from error
        payload = response.json()
        _raise_for_payload(payload, path)
        if not isinstance(payload, Mapping):
            raise DeezerMetadataError("deezer search: unexpected payload")
        return payload

    def search_tracks(self, query: str, limit: int = 50) -> list[Track]:
        payload = self._search("search", query, limit)
        return [
            self._track(item)
            for item in payload.get("data") or []
            if isinstance(item, Mapping)
        ]

    def search_albums(self, query: str, limit: int = 25) -> list[Album]:
        payload = self._search("search/album", query, limit)
        return [
            self._album(item)
            for item in payload.get("data") or []
            if isinstance(item, Mapping)
        ]

