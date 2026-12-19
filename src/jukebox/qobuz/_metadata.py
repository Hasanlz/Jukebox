"""Metadata-only Qobuz client for the torrent intake path.

This module answers a Qobuz track, album, artist or playlist URL with the
normalized domain objects the planner needs.  It deliberately does not
import :mod:`jukebox.qobuz.live`: no streaming method, no account
login, no subscription check and no account environment variable is
reachable here.

Qobuz's public catalogue endpoints answer with the app id embedded in
open.qobuz.com's bundle.  Where a bundle also exposes an anonymous/public
token it is cached for the process and refreshed once on a 401; when it
does not, the request simply goes out app-id-only and the server decides.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from jukebox.domain import Album, Artist, Playlist, Track, renumber
from jukebox.intake._urls import parse_url
from jukebox.qobuz._secrets import (
    fetch_app_credentials,
    fetch_public_credentials,
)

log = logging.getLogger(__name__)

_BASE = "https://www.qobuz.com/api.json/0.2/"
_PAGE_SIZE = 500
_ATTEMPTS = 3
_BACKOFF_SECONDS = 0.5
_MAX_RETRY_AFTER = 10.0
_REQUEST_BUDGET = 2000

# Qobuz intermittently 400s/429s/5xxs while a backend is degraded.  These
# are transient; a definitive answer (401/404) is not retried.
_RETRYABLE_STATUS = {400, 429, 500, 502, 503, 504}
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:83.0)"
        " Gecko/20100101 Firefox/83.0"
    ),
    "Content-Type": "application/json;charset=UTF-8",
}
_COVER_KEYS = ("extralarge", "large", "medium", "small", "thumbnail")
_YEAR_FIELDS = (
    "release_date_original",
    "release_date_download",
    "release_date_stream",
    "release_date_purchase",
    "released_at",
    "created_at",
)


class QobuzMetadataError(RuntimeError):
    """A definitive metadata failure, never a request for a login."""


def _display_name(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name")
    return str(value or "").strip()


def _first_artist(value: Any) -> str:
    if isinstance(value, list):
        for item in value:
            name = _display_name(item)
            if name:
                return name
    return ""


def _cover(image: Any) -> str | None:
    if not isinstance(image, dict):
        return None
    for key in _COVER_KEYS:
        value = image.get(key)
        if value:
            return str(value)
    return None


def _year_from(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        if 1000 <= number <= 3000:
            return number
        if number > 1_000_000_000:
            return datetime.fromtimestamp(number, tz=UTC).year
        return None
    match = re.match(r"\s*(\d{4})", str(value))
    return int(match.group(1)) if match else None


def _item_year(payload: dict[str, Any]) -> int | None:
    for field in _YEAR_FIELDS:
        year = _year_from(payload.get(field))
        if year is not None:
            return year
    return None


def _item_id(payload: dict[str, Any]) -> str:
    value = payload.get("id") or payload.get("qobuz_id")
    return str(value) if value is not None else ""


class QobuzMetadata:
    """A Qobuz :class:`~jukebox.intake.MetadataPlatform` adapter."""

    name = "qobuz"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        app_id: str | None = None,
        app_secret: str | None = None,
        token: str | None = None,
        token_provider: Callable[[], str | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        page_size: int = _PAGE_SIZE,
        max_requests: int = _REQUEST_BUDGET,
    ) -> None:
        self._http = client or httpx.Client(
            headers=dict(_HEADERS),
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, read=60.0),
        )
        self._app_id = (app_id or "").strip()
        self._app_secret = (app_secret or "").strip()
        self._token = (token or "").strip()
        self._token_provider = token_provider
        self._sleep = sleep
        self._page_size = max(1, int(page_size))
        self._max_requests = max(1, int(max_requests))
        self._requests = 0

        self._tracks: dict[str, Track] = {}
        self._track_payloads: dict[str, dict[str, Any]] = {}
        self._albums: dict[str, Album] = {}
        self._album_tracks: dict[str, list[Track]] = {}
        self._album_payloads: dict[str, dict[str, Any]] = {}
        self._artists: dict[str, dict[str, Any]] = {}
        self._artist_albums: dict[str, list[Album]] = {}
        self._playlists: dict[str, Playlist] = {}
        self._playlist_tracks: dict[str, list[Track]] = {}
        self._playlist_payloads: dict[str, dict[str, Any]] = {}

    # -- public MetadataPlatform surface ---------------------------------

    def parse_url(self, url: str) -> tuple[str, str]:
        target = parse_url(url)
        if target.platform != self.name:
            raise ValueError(f"not a Qobuz URL: {url}")
        return target.kind, target.native_id

    def track(self, native_id: str) -> Track:
        key = str(native_id)
        if key in self._tracks:
            return self._tracks[key]
        payload = self._call("track/get", track_id=key)
        self._track_payloads[key] = payload
        album_payload = payload.get("album") or {}
        if isinstance(album_payload, dict) and _item_id(album_payload):
            self._albums.setdefault(
                _item_id(album_payload), self._album(album_payload)
            )
        track = self._track(payload)
        self._tracks[key] = track
        return track

    def album(self, native_id: str) -> Album:
        key = str(native_id)
        if key in self._albums and key in self._album_tracks:
            return self._albums[key]
        payload = self._call("album/get", album_id=key)
        album = self._album(payload)
        items = self._items(payload.get("tracks"))
        tracks = [
            self._track(
                item,
                album_payload=payload,
                collection=album.title,
                track_total=album.tracks_count or len(items),
            )
            for item in items
        ]
        for item, track in zip(items, tracks):
            self._track_payloads[_item_id(item)] = item
            self._tracks[_item_id(item)] = track
        self._album_payloads[key] = payload
        self._albums[key] = album
        self._album_tracks[key] = tracks
        return album

    def album_tracks(self, native_id: str) -> list[Track]:
        key = str(native_id)
        if key not in self._album_tracks:
            self.album(key)
        return list(self._album_tracks[key])

    def artist(self, native_id: str) -> Artist:
        key = str(native_id)
        payload = self._artist_payload(key)
        return Artist(
            id=_item_id(payload) or key,
            name=_display_name(payload) or _first_artist(payload.get("artists")),
            platform=self.name,
            native_id=key,
            url=f"https://play.qobuz.com/artist/{key}",
        )

    def artist_albums(self, native_id: str) -> list[Album]:
        key = str(native_id)
        if key in self._artist_albums:
            return list(self._artist_albums[key])

        payload = self._artist_payload(key)
        albums_payload = payload.get("albums")
        albums: list[Album] = []
        seen: set[str] = set()
        total: int | None = None
        offset = 0

        if isinstance(albums_payload, dict):
            items = self._items(albums_payload)
            total = self._total(albums_payload, payload.get("albums_count"))
            offset = int(albums_payload.get("offset") or 0) + len(items)
            for item in items:
                self._remember_album(item, albums, seen)

        if total is None or len(albums) < total:
            while True:
                page = self._call(
                    "artist/get",
                    artist_id=key,
                    extra="albums",
                    limit=self._page_size,
                    offset=offset,
                )
                items = self._items(page.get("albums"))
                total = self._total(
                    page.get("albums"), page.get("albums_count") or total
                )
                for item in items:
                    self._remember_album(item, albums, seen)
                if not items:
                    break
                offset += self._page_size
                if total is not None and len(albums) >= total:
                    break

        self._artist_albums[key] = albums
        return list(albums)

    def artist_tracks(self, native_id: str) -> list[Track]:
        tracks: list[Track] = []
        for album in self.artist_albums(native_id):
            album_id = album.native_id or album.id
            if album_id:
                tracks.extend(self.album_tracks(album_id))
        return tracks

    # -- catalog search (TUI search tab) ---------------------------------

    def search_tracks(self, query: str, limit: int = 50) -> list[Track]:
        payload = self._call("track/search", query=query, limit=limit)
        items = self._items(payload.get("tracks"))
        return [self._track(item) for item in items]

    def search_albums(self, query: str, limit: int = 25) -> list[Album]:
        payload = self._call("album/search", query=query, limit=limit)
        items = self._items(payload.get("albums"))
        return [self._album(item) for item in items]

    def playlist(self, native_id: str) -> Playlist:
        key = str(native_id)
        if key in self._playlists:
            return self._playlists[key]
        payload = self._playlist_payload(key)
        playlist = Playlist(
            id=_item_id(payload) or key,
            title=payload.get("name") or payload.get("title") or "",
            platform=self.name,
            native_id=key,
            url=f"https://play.qobuz.com/playlist/{key}",
            track_count=self._total(
                payload.get("tracks"), payload.get("tracks_count")
            ),
        )
        items = self._items(payload.get("tracks"))
        tracks = renumber(
            self._track(
                item,
                album_payload=item.get("album") or {},
                collection=playlist.title,
            )
            for item in items
        )
        for item, track in zip(items, tracks):
            self._track_payloads[_item_id(item)] = item
            self._tracks[_item_id(item)] = track
        self._playlists[key] = playlist
        self._playlist_tracks[key] = tracks
        return playlist

    def playlist_tracks(self, native_id: str) -> list[Track]:
        key = str(native_id)
        if key not in self._playlist_tracks:
            self.playlist(key)
        return list(self._playlist_tracks[key])

    def cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        cover = getattr(item, "cover_url", None)
        if cover:
            return cover
        native_id = getattr(item, "native_id", None) or getattr(item, "id", "")
        if isinstance(item, Track):
            payload = self._track_payloads.get(str(native_id))
            if payload is not None:
                return _cover((payload.get("album") or {}).get("image"))
        if isinstance(item, Album):
            payload = self._album_payloads.get(str(native_id))
            if payload is not None:
                return _cover(payload.get("image"))
        if isinstance(item, Playlist):
            payload = self._playlist_payloads.get(str(native_id))
            if payload is not None:
                return _cover(payload.get("image"))
        return None

    # -- payload to domain ------------------------------------------------

    def _album(self, payload: dict[str, Any]) -> Album:
        album_artist = _display_name(payload.get("artist")) or _first_artist(
            payload.get("artists")
        )
        return Album(
            id=_item_id(payload),
            title=str(payload.get("title") or ""),
            artist=album_artist,
            tracks_count=payload.get("tracks_count"),
            year=_item_year(payload),
            album_artist=album_artist or None,
            release_type=payload.get("release_type")
            or payload.get("product_type"),
            cover_url=_cover(payload.get("image")),
            platform=self.name,
            native_id=_item_id(payload) or None,
        )

    def _track(
        self,
        payload: dict[str, Any],
        *,
        album_payload: dict[str, Any] | None = None,
        collection: str | None = None,
        track_total: int | None = None,
    ) -> Track:
        album_payload = album_payload or payload.get("album") or {}
        album_title = str(album_payload.get("title") or "").strip() or None
        album_artist = _display_name(album_payload.get("artist")) or _first_artist(
            album_payload.get("artists")
        )
        artist = (
            _display_name(payload.get("performer"))
            or _first_artist(payload.get("artists"))
            or album_artist
        )
        total = track_total
        if total is None:
            total = album_payload.get("tracks_count")
        return Track(
            id=_item_id(payload),
            title=str(payload.get("title") or ""),
            artist=artist,
            album=album_title,
            track_number=payload.get("track_number"),
            duration_seconds=payload.get("duration"),
            collection=collection,
            track_total=total,
            album_artist=album_artist or None,
            platform=self.name,
            native_id=_item_id(payload) or None,
            year=_item_year(payload) or _item_year(album_payload),
            disc_number=payload.get("media_number"),
            isrc=payload.get("isrc"),
            cover_url=_cover(album_payload.get("image"))
            or _cover(payload.get("image")),
        )

    @staticmethod
    def _items(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, dict):
            items = value.get("items")
            if isinstance(items, list):
                return [item for item in items if isinstance(item, dict)]
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        return []

    @staticmethod
    def _total(value: Any, fallback: Any = None) -> int | None:
        number = None
        if isinstance(value, dict):
            number = value.get("total")
        if number is None:
            number = fallback
        try:
            return int(number) if number is not None else None
        except (TypeError, ValueError):
            return None

    def _remember_album(
        self,
        payload: dict[str, Any],
        albums: list[Album],
        seen: set[str],
    ) -> None:
        key = _item_id(payload)
        if not key or key in seen:
            return
        seen.add(key)
        album = self._album(payload)
        self._albums.setdefault(key, album)
        albums.append(album)

    # -- paginated resources ---------------------------------------------

    def _artist_payload(self, artist_id: str) -> dict[str, Any]:
        if artist_id in self._artists:
            return self._artists[artist_id]
        payload = self._call("artist/get", artist_id=artist_id)
        self._artists[artist_id] = payload
        return payload

    def _playlist_payload(self, playlist_id: str) -> dict[str, Any]:
        if playlist_id in self._playlist_payloads:
            return self._playlist_payloads[playlist_id]

        items: list[dict[str, Any]] = []
        first: dict[str, Any] = {}
        offset = 0
        total: int | None = None
        while True:
            payload = self._call(
                "playlist/get",
                playlist_id=playlist_id,
                extra="tracks",
                limit=self._page_size,
                offset=offset,
            )
            if not first:
                first = payload
            batch = self._items(payload.get("tracks"))
            items.extend(batch)
            total = self._total(
                payload.get("tracks"), payload.get("tracks_count") or total
            )
            offset += self._page_size
            if not batch:
                break
            if total is not None and len(items) >= total:
                break
        first["tracks"] = {"items": items, "total": total or len(items)}
        self._playlist_payloads[playlist_id] = first
        return first

    # -- HTTP -------------------------------------------------------------

    def _backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = _BACKOFF_SECONDS * (2 ** (attempt - 1))
        if retry_after:
            try:
                delay = max(delay, min(float(retry_after), _MAX_RETRY_AFTER))
            except ValueError:
                pass
        self._sleep(delay)

    def _ensure_credentials(self) -> None:
        if self._app_id:
            return
        try:
            app_id, secret, token = fetch_public_credentials(client=self._http)
        except Exception as public_error:
            try:
                app_id, secrets = fetch_app_credentials(client=self._http)
            except Exception as web_error:
                raise QobuzMetadataError(
                    "Qobuz metadata unavailable: could not discover the"
                    f" public app id ({public_error}); web player bundle:"
                    f" {web_error}"
                ) from web_error
            secret = secrets[0] if secrets else ""
            token = ""
        self._app_id = app_id
        self._app_secret = secret
        if not self._token:
            self._token = token

    def _refresh_token(self) -> None:
        """One refresh attempt, then fall back to an app-id-only request."""
        previous = self._token
        if self._token_provider is not None:
            try:
                token = self._token_provider()
            except Exception as error:
                log.warning("qobuz anonymous token refresh failed: %s", error)
                token = ""
        else:
            try:
                _, _, token = fetch_public_credentials(client=self._http)
            except Exception as error:
                log.warning("qobuz anonymous token refresh failed: %s", error)
                token = ""
        token = (token or "").strip()
        self._token = token if token and token != previous else ""

    def _headers(self) -> dict[str, str]:
        headers = dict(_HEADERS)
        headers["X-App-Id"] = self._app_id
        if self._token:
            headers["X-User-Auth-Token"] = self._token
        return headers

    def _call(self, endpoint: str, **params: Any) -> dict[str, Any]:
        self._ensure_credentials()
        attempt = 1
        refreshed = False
        last_status: int | None = None
        last_error: Exception | None = None

        while True:
            self._requests += 1
            if self._requests > self._max_requests:
                raise QobuzMetadataError(
                    "Qobuz metadata unavailable: request budget of"
                    f" {self._max_requests} exceeded while reading"
                    f" {endpoint}"
                )
            query = dict(params)
            query["app_id"] = self._app_id
            try:
                response = self._http.get(
                    _BASE + endpoint,
                    params=query,
                    headers=self._headers(),
                )
            except (httpx.TimeoutException, httpx.TransportError) as error:
                last_error = error
                if attempt >= _ATTEMPTS:
                    break
                self._backoff(attempt)
                attempt += 1
                continue

            status = response.status_code
            if status == 401 and not refreshed:
                # An expired anonymous token gets exactly one refresh.  If
                # the refresh yields nothing, the retry is app-id-only.
                refreshed = True
                self._refresh_token()
                continue
            if status in _RETRYABLE_STATUS:
                last_status = status
                last_error = RuntimeError(
                    f"HTTP {status}: {response.text.strip()[:200]}"
                )
                log.warning(
                    "    qobuz %s attempt %d HTTP %s (retryable)",
                    endpoint,
                    attempt,
                    status,
                )
                if attempt >= _ATTEMPTS:
                    break
                self._backoff(attempt, response.headers.get("Retry-After"))
                attempt += 1
                continue
            if status >= 400:
                raise QobuzMetadataError(
                    self._http_message(endpoint, status, response.text)
                )
            try:
                return response.json()
            except ValueError as error:
                raise QobuzMetadataError(
                    "Qobuz metadata unavailable: invalid JSON from"
                    f" {endpoint} (HTTP {status})"
                ) from error

        raise QobuzMetadataError(
            self._http_message(endpoint, last_status, str(last_error or ""))
        )

    @staticmethod
    def _http_message(
        endpoint: str,
        status: int | None,
        detail: str,
    ) -> str:
        text = (detail or "").strip()
        candidate = text
        prefix = re.match(r"^HTTP \d+:\s*(.*)$", candidate, re.S)
        if prefix:
            candidate = prefix.group(1).strip()
        reason = ""
        if candidate:
            try:
                payload = json.loads(candidate)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                for key in ("message", "description", "error", "detail"):
                    value = payload.get(key)
                    if isinstance(value, dict):
                        value = value.get("message") or value.get("description")
                    if isinstance(value, str) and value.strip():
                        reason = value.strip()
                        break
            if not reason:
                reason = re.sub(r"\s+", " ", text)
        reason = reason[:200]
        if status == 401:
            return (
                "Qobuz metadata unavailable (HTTP 401) while reading"
                f" {endpoint}: the anonymous token was rejected"
            )
        status_text = f"HTTP {status}" if status is not None else "no response"
        return (
            f"Qobuz metadata unavailable ({status_text}) while reading"
            f" {endpoint}: {reason}"
        )
