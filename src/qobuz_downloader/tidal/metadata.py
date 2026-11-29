"""Metadata-only Tidal adapter for URL intake.

Every request uses the public partner token, so track, album, artist and
playlist URLs resolve without a cached user login, a device flow or the
playback endpoint.  The streaming client in this package is untouched and
keeps owning those concerns.

Tidal's v1 API is inconsistent about response shapes: album track items may
carry a nested ``album`` object or only an ``albumTitle`` string, and playlist
entries are wrapped in an ``item`` envelope.  Both forms are normalized here so
the router sees one :class:`~qobuz_downloader.domain.Track`.
"""

from __future__ import annotations

from typing import Any

import httpx

from qobuz_downloader.domain import Album, Artist, Playlist, Track
from qobuz_downloader.intake._urls import parse_url
from qobuz_downloader.tidal._api import (
    API_BASE,
    PARTNER_TOKEN,
    cover_url as _image_url,
    release_year,
)


class TidalMetadataError(RuntimeError):
    """A Tidal metadata request failed; the message names the item."""


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _artist_name(raw: Any) -> str:
    """The primary artist name from Tidal's ``artist``/``artists`` shape."""
    if not isinstance(raw, dict):
        return ""
    artist = raw.get("artist")
    if isinstance(artist, dict) and artist.get("name"):
        return str(artist["name"])
    for entry in raw.get("artists") or []:
        if isinstance(entry, dict) and entry.get("name"):
            return str(entry["name"])
    return ""


def _total(raw: Any) -> int | None:
    """Track total from either ``numberOfTracks`` or ``numberOfItems``."""
    if not isinstance(raw, dict):
        return None
    for key in ("numberOfTracks", "numberOfItems"):
        value = _as_int(raw.get(key))
        if value is not None:
            return value
    return None


def _unwrap(raw: Any) -> dict[str, Any] | None:
    """Strip Tidal's optional ``{"item": ...}`` envelope."""
    if not isinstance(raw, dict):
        return None
    if "item" in raw:
        item = raw["item"]
        return item if isinstance(item, dict) else None
    return raw


def _playlist_entry(raw: Any) -> dict[str, Any] | None:
    """One playable playlist entry, or ``None`` for an unavailable item."""
    if not isinstance(raw, dict):
        return None
    if "item" in raw and raw.get("type") not in (None, "track"):
        return None
    item = _unwrap(raw)
    if item is None or item.get("id") is None:
        return None
    return item


class TidalMetadata:
    """Track/album/artist/playlist metadata from Tidal's public partner API."""

    name = "tidal"

    def __init__(
        self,
        http: httpx.Client | None = None,
        *,
        country: str = "US",
        page_size: int = 100,
    ) -> None:
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        self._http = http or httpx.Client(
            timeout=httpx.Timeout(30.0, read=60.0), follow_redirects=True
        )
        self._country = country
        self._page_size = page_size
        # Artist expansions would otherwise request each album twice: once
        # for its fields and again to resolve its tracks.
        self._albums: dict[str, Album] = {}
        self._album_payloads: dict[str, dict[str, Any]] = {}

    # -- MetadataPlatform -------------------------------------------------

    def parse_url(self, url: str) -> tuple[str, str]:
        target = parse_url(url)
        if target.platform != self.name:
            raise ValueError(f"not a {self.name} URL: {url}")
        return target.kind, target.native_id

    def track(self, native_id: str) -> Track:
        payload = self._get(
            f"tracks/{native_id}", subject=f"tidal track {native_id}"
        )
        return self._track(payload)

    def album(self, native_id: str) -> Album:
        cached = self._albums.get(native_id)
        if cached is not None:
            return cached
        payload = self._get(
            f"albums/{native_id}", subject=f"tidal album {native_id}"
        )
        album = self._album(payload, native_id)
        self._remember(native_id, payload, album)
        return album

    def album_tracks(self, native_id: str) -> list[Track]:
        album_payload = self._album_payloads.get(native_id)
        if album_payload is None:
            # A direct album_tracks call (not preceded by album()) still needs
            # the album's year, artist, cover and track total for each track.
            self.album(native_id)
            album_payload = self._album_payloads.get(native_id)
        items = self._get_items(
            f"albums/{native_id}/tracks",
            subject=f"tidal album {native_id} tracks",
        )
        tracks: list[Track] = []
        for raw in items:
            item = _unwrap(raw)
            if item is None or item.get("id") is None:
                continue
            tracks.append(self._track(item, album=album_payload))
        return tracks

    def artist(self, native_id: str) -> Artist:
        payload = self._get(
            f"artists/{native_id}", subject=f"tidal artist {native_id}"
        )
        ident = str(payload.get("id") or native_id)
        return Artist(
            id=ident,
            name=str(payload.get("name") or ""),
            platform=self.name,
            native_id=ident,
        )

    def artist_albums(self, native_id: str) -> list[Album]:
        items = self._get_items(
            f"artists/{native_id}/albums",
            subject=f"tidal artist {native_id} albums",
        )
        albums: list[Album] = []
        for raw in items:
            item = _unwrap(raw)
            if item is None or item.get("id") is None:
                continue
            key = str(item["id"])
            album = self._album(item, key)
            self._remember(key, item, album)
            albums.append(album)
        return albums

    def artist_tracks(self, native_id: str) -> list[Track]:
        tracks: list[Track] = []
        for album in self.artist_albums(native_id):
            tracks.extend(self.album_tracks(album.native_id or album.id))
        return tracks

    def playlist(self, native_id: str) -> Playlist:
        payload = self._get(
            f"playlists/{native_id}", subject=f"tidal playlist {native_id}"
        )
        ident = str(payload.get("uuid") or payload.get("id") or native_id)
        return Playlist(
            id=ident,
            title=str(payload.get("title") or payload.get("name") or ""),
            platform=self.name,
            native_id=ident,
            track_count=_total(payload),
        )

    def playlist_tracks(self, native_id: str) -> list[Track]:
        items = self._get_items(
            f"playlists/{native_id}/tracks",
            subject=f"tidal playlist {native_id} tracks",
        )
        # Preserve playlist order and duplicate entries: this is a list walk,
        # never a set or an id-keyed dictionary.
        tracks: list[Track] = []
        for raw in items:
            item = _playlist_entry(raw)
            if item is not None:
                tracks.append(self._track(item))
        return tracks

    def cover_url(
        self, item: Track | Album | Artist | Playlist
    ) -> str | None:
        return getattr(item, "cover_url", None) or None

    # -- catalog search (TUI search tab) ---------------------------------

    def search_tracks(self, query: str, limit: int = 50) -> list[Track]:
        payload = self._get(
            "search",
            subject="tidal search",
            query=query,
            types="tracks",
            limit=limit,
        )
        items = (payload.get("tracks") or {}).get("items") or []
        tracks: list[Track] = []
        for raw in items:
            item = _unwrap(raw)
            if item is not None and item.get("id") is not None:
                tracks.append(self._track(item))
        return tracks

    def search_albums(self, query: str, limit: int = 25) -> list[Album]:
        payload = self._get(
            "search",
            subject="tidal search",
            query=query,
            types="albums",
            limit=limit,
        )
        items = (payload.get("albums") or {}).get("items") or []
        albums: list[Album] = []
        for raw in items:
            item = _unwrap(raw)
            if item is not None and item.get("id") is not None:
                albums.append(self._album(item, str(item["id"])))
        return albums

    # -- request plumbing -------------------------------------------------

    def _get(self, path: str, *, subject: str, **params: Any) -> Any:
        response = self._http.get(
            API_BASE + path,
            params={"countryCode": self._country, **params},
            headers={"X-Tidal-Token": PARTNER_TOKEN},
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status == 404:
                raise TidalMetadataError(
                    f"{subject} not found (HTTP 404)"
                ) from error
            raise TidalMetadataError(
                f"{subject} request failed (HTTP {status})"
            ) from error
        return response.json()

    def _get_items(self, path: str, *, subject: str) -> list[Any]:
        """Read every page of a Tidal list resource (limit/offset)."""
        items: list[Any] = []
        offset = 0
        while True:
            payload = self._get(
                path,
                subject=subject,
                limit=self._page_size,
                offset=offset,
            )
            batch = payload.get("items") or []
            items.extend(batch)
            total = _as_int(payload.get("totalNumberOfItems"))
            offset += len(batch)
            if not batch or total is None or offset >= total:
                return items

    # -- response mapping -------------------------------------------------

    def _remember(
        self, native_id: str, payload: dict[str, Any], album: Album
    ) -> None:
        self._albums[native_id] = album
        self._album_payloads[native_id] = payload
        key = album.native_id or album.id
        if key and key != native_id:
            self._albums[key] = album
            self._album_payloads[key] = payload

    def _album(self, raw: dict[str, Any], native_id: str) -> Album:
        ident = str(raw.get("id") or raw.get("uuid") or native_id)
        artist = _artist_name(raw)
        release_type = raw.get("type")
        return Album(
            id=ident,
            title=str(raw.get("title") or raw.get("name") or ""),
            artist=artist,
            tracks_count=_total(raw),
            year=release_year(raw.get("releaseDate")),
            album_artist=artist or None,
            release_type=str(release_type).lower() if release_type else None,
            cover_url=_image_url(raw.get("cover")),
            platform=self.name,
            native_id=ident,
        )

    def _track(
        self,
        raw: dict[str, Any],
        *,
        album: dict[str, Any] | None = None,
    ) -> Track:
        nested = raw.get("album")
        context: dict[str, Any] = dict(nested) if isinstance(nested, dict) else {}
        if album is not None:
            # The album endpoint wins over a partial nested album object.
            context.update(album)

        album_title = context.get("title") or raw.get("albumTitle")
        album_artist = _artist_name(context) or None
        ident = raw.get("id")
        return Track(
            id=str(ident),
            title=str(raw.get("title") or ""),
            artist=_artist_name(raw) or album_artist or "",
            album=str(album_title) if album_title else None,
            track_number=_as_int(raw.get("trackNumber")),
            duration_seconds=_as_int(raw.get("duration")),
            track_total=_total(context),
            album_artist=album_artist,
            platform=self.name,
            native_id=str(ident) if ident is not None else None,
            year=release_year(context.get("releaseDate")),
            disc_number=_as_int(raw.get("volumeNumber")),
            isrc=raw.get("isrc") or None,
            cover_url=_image_url(context.get("cover") or raw.get("cover")),
        )
