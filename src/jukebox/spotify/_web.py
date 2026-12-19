"""Spotify's client-credentials Web API, metadata only.

Credentials are optional syntactic sugar: they unlock full track objects,
multi-disc album tracks and artist discographies.  If they are missing,
rejected or expire, the adapter degrades to the public embed path instead of
failing a run.  There is no user login, OAuth redirect, cookie or premium
check anywhere in this module.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from jukebox.domain import Album, Artist, Playlist, Track
from jukebox.intake import parse_url
from jukebox.spotify._common import RetryingHTTP, json_object, page_url
from jukebox.spotify._embed import EmbedSpotify
from jukebox.spotify._errors import (
    SpotifyCredentialsError,
    SpotifyHTTPError,
)
from jukebox.spotify._mapping import (
    album_from_web,
    artist_from_web,
    native_id as payload_id,
    playlist_from_web,
    track_from_web,
)

log = logging.getLogger(__name__)

_API_BASE = "https://api.spotify.com/v1"
_TOKEN_URL = "https://accounts.spotify.com/api/token"
_ALBUM_PAGE_SIZE = 50
_PLAYLIST_PAGE_SIZE = 100
_ARTIST_PAGE_SIZE = 50
_MAX_PAGES = 10_000
_ALBUM_GROUPS = "album,single,ep,compilation"

_AUTO_FALLBACK = object()


class SpotifyWeb:
    """A metadata adapter over Spotify's application-only Web API."""

    name = "spotify"

    def __init__(
        self,
        client_id: str = "",
        client_secret: str = "",
        http: httpx.Client | None = None,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
        attempts: int = 3,
        backoff: float = 0.5,
        max_workers: int = 4,
        fallback: Any = _AUTO_FALLBACK,
        public_fallback: bool = True,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http or client or httpx.Client(
            headers={"User-Agent": "jukebox/0.3 (metadata only)"},
            timeout=30.0,
        )
        self._retry = RetryingHTTP(
            self._http, sleep=sleep, attempts=attempts, backoff=backoff
        )
        self._max_workers = max(1, max_workers)
        self._token: str | None = None
        self._raw: dict[tuple[str, str], dict[str, Any]] = {}
        self._cache: dict[tuple[str, str], Any] = {}
        if fallback is _AUTO_FALLBACK:
            fallback = (
                EmbedSpotify(
                    http=self._http,
                    sleep=sleep,
                    attempts=attempts,
                    backoff=backoff,
                    max_workers=max_workers,
                )
                if public_fallback
                else None
            )
        elif fallback is False or fallback is True:
            # ``False``/``True`` are convenient booleans for "disable" and
            # "use the default public fallback"; never treat them as objects.
            fallback = (
                EmbedSpotify(
                    http=self._http,
                    sleep=sleep,
                    attempts=attempts,
                    backoff=backoff,
                    max_workers=max_workers,
                )
                if fallback and public_fallback
                else None
            )
        self._fallback = fallback
        self._degraded = False

    # -- contract -----------------------------------------------------
    def parse_url(self, url: str) -> tuple[str, str]:
        target = parse_url(url)
        if target.platform != self.name:
            raise ValueError(f"not a Spotify URL: {url}")
        return target.kind, target.native_id

    def track(self, native_id: str) -> Track:
        return self._with_fallback("track", native_id)

    def album(self, native_id: str) -> Album:
        return self._with_fallback("album", native_id)

    def album_tracks(self, native_id: str) -> list[Track]:
        return self._with_fallback("album_tracks", native_id)

    def artist(self, native_id: str) -> Artist:
        return self._with_fallback("artist", native_id)

    def artist_albums(self, native_id: str) -> list[Album]:
        return self._with_fallback("artist_albums", native_id)

    def artist_tracks(self, native_id: str) -> list[Track]:
        return self._with_fallback("artist_tracks", native_id)

    def playlist(self, native_id: str) -> Playlist:
        return self._with_fallback("playlist", native_id)

    def playlist_tracks(self, native_id: str) -> list[Track]:
        return self._with_fallback("playlist_tracks", native_id)

    def cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        return self._with_fallback("cover_url", item)

    # -- endpoints ----------------------------------------------------
    def _track(self, native_id: str) -> Track:
        key = ("track", native_id)
        if key in self._cache:
            return self._cache[key]
        payload = self._api_get(f"{_API_BASE}/tracks/{native_id}")
        self._raw[key] = payload
        track = track_from_web(payload)
        self._cache[key] = track
        return track

    def _album(self, native_id: str) -> Album:
        key = ("album", native_id)
        if key in self._cache:
            return self._cache[key]
        payload = self._album_payload(native_id)
        album = album_from_web(payload)
        self._cache[key] = album
        return album

    def _album_tracks(self, native_id: str) -> list[Track]:
        key = ("album_tracks", native_id)
        if key in self._cache:
            return list(self._cache[key])

        album: Album | None = None
        try:
            album = self._album(native_id)
        except SpotifyCredentialsError:
            raise
        except SpotifyHTTPError:
            # Tracks can still be planned at track level when album metadata
            # is unavailable; the router fills what it can.
            album = None

        endpoint = f"{_API_BASE}/albums/{native_id}/tracks?limit={_ALBUM_PAGE_SIZE}"
        first = None
        raw_album = self._raw.get(("album", native_id))
        if raw_album is not None:
            tracks_page = raw_album.get("tracks")
            if isinstance(tracks_page, dict) and tracks_page.get("items"):
                first = tracks_page
        items, total = self._pages(
            endpoint,
            page_size=_ALBUM_PAGE_SIZE,
            first_payload=first,
        )
        total = (
            album.tracks_count
            if album is not None and album.tracks_count is not None
            else total
        )
        if total is None:
            total = len(items)
        album_payload = self._raw.get(("album", native_id), {})
        tracks = [
            track_from_web(
                payload,
                album=album_payload,
                collection=album.title if album is not None else None,
                track_total=total,
            )
            for payload in items
            if isinstance(payload, dict) and payload_id(payload)
        ]
        self._cache[key] = tracks
        return list(tracks)

    def _artist(self, native_id: str) -> Artist:
        key = ("artist", native_id)
        if key in self._cache:
            return self._cache[key]
        payload = self._api_get(f"{_API_BASE}/artists/{native_id}")
        self._raw[key] = payload
        artist = artist_from_web(payload)
        self._cache[key] = artist
        return artist

    def _artist_albums(self, native_id: str) -> list[Album]:
        key = ("artist_albums", native_id)
        if key in self._cache:
            return list(self._cache[key])
        endpoint = f"{_API_BASE}/artists/{native_id}/albums"
        items, _total = self._pages(
            endpoint,
            params={
                "include_groups": _ALBUM_GROUPS,
                "limit": _ARTIST_PAGE_SIZE,
            },
            page_size=_ARTIST_PAGE_SIZE,
        )
        albums = [
            album_from_web(payload)
            for payload in items
            if isinstance(payload, dict) and payload_id(payload)
        ]
        # Discographies read chronologically: albums, singles, EPs and
        # compilations together, oldest first, with a stable tie-break.
        albums.sort(
            key=lambda item: (
                item.year if item.year is not None else 9999,
                (item.title or "").casefold(),
            )
        )
        self._cache[key] = albums
        return list(albums)

    def _artist_tracks(self, native_id: str) -> list[Track]:
        key = ("artist_tracks", native_id)
        if key in self._cache:
            return list(self._cache[key])
        albums = self._artist_albums(native_id)
        grouped = self._parallel(
            albums, lambda album: self._album_tracks(album.native_id or album.id)
        )
        tracks = [track for group in grouped for track in group]
        self._cache[key] = tracks
        return list(tracks)

    def _playlist(self, native_id: str) -> Playlist:
        key = ("playlist", native_id)
        if key in self._cache:
            return self._cache[key]
        payload = self._playlist_payload(native_id)
        playlist = playlist_from_web(payload)
        self._cache[key] = playlist
        return playlist

    def _playlist_tracks(self, native_id: str) -> list[Track]:
        key = ("playlist_tracks", native_id)
        if key in self._cache:
            return list(self._cache[key])
        endpoint = (
            f"{_API_BASE}/playlists/{native_id}/tracks"
            f"?limit={_PLAYLIST_PAGE_SIZE}"
        )
        first = None
        raw_playlist = self._raw.get(("playlist", native_id))
        if raw_playlist is not None:
            tracks_page = raw_playlist.get("tracks")
            if isinstance(tracks_page, dict) and tracks_page.get("items"):
                first = tracks_page
        items, _total = self._pages(
            endpoint,
            page_size=_PLAYLIST_PAGE_SIZE,
            first_payload=first,
        )

        playlist = self._cache.get(("playlist", native_id))
        collection = playlist.title if isinstance(playlist, Playlist) else None
        raw_tracks = [
            self._playlist_track(item)
            for item in items
        ]
        raw_tracks = [track for track in raw_tracks if track is not None]
        albums = self._enrich_playlist_albums(raw_tracks)
        tracks = []
        for payload in raw_tracks:
            album_payload = albums.get(self._album_id(payload))
            tracks.append(
                track_from_web(
                    payload,
                    album=album_payload,
                    collection=collection,
                )
            )
        self._cache[key] = tracks
        return list(tracks)

    # -- fetch/pagination ---------------------------------------------
    def _album_payload(self, native_id: str) -> dict[str, Any]:
        key = ("album", native_id)
        payload = self._raw.get(key)
        if payload is None:
            payload = self._api_get(f"{_API_BASE}/albums/{native_id}")
            self._raw[key] = payload
        return payload

    def _playlist_payload(self, native_id: str) -> dict[str, Any]:
        key = ("playlist", native_id)
        payload = self._raw.get(key)
        if payload is None:
            payload = self._api_get(f"{_API_BASE}/playlists/{native_id}")
            self._raw[key] = payload
        return payload

    def _pages(
        self,
        first_url: str,
        *,
        params: dict[str, Any] | None = None,
        page_size: int,
        first_payload: dict[str, Any] | None = None,
    ) -> tuple[list[Any], int | None]:
        payload = first_payload or self._api_get(first_url, params=params)
        items: list[Any] = []
        current = first_url
        if params:
            parts = urlsplit(first_url)
            merged = dict(parse_qsl(parts.query, keep_blank_values=True))
            merged.update(
                {
                    str(key): str(value)
                    for key, value in params.items()
                    if value is not None
                }
            )
            current = urlunsplit(
                (
                    parts.scheme,
                    parts.netloc,
                    parts.path,
                    urlencode(merged),
                    parts.fragment,
                )
            )
        total = payload.get("total")
        for _ in range(_MAX_PAGES):
            batch = payload.get("items")
            if isinstance(batch, list):
                items.extend(batch)
            next_url = page_url(
                current,
                payload,
                item_count=len(items),
                total=total,
                page_size=page_size,
            )
            if not next_url:
                break
            current = next_url if "://" in next_url else urljoin(current, next_url)
            payload = self._api_get(current)
            total = payload.get("total", total)
        return items, total

    @staticmethod
    def _playlist_track(item: Any) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        if item.get("is_local"):
            return None
        track = item.get("track") or item.get("item")
        if not isinstance(track, dict):
            return None
        kind = track.get("type")
        if kind not in (None, "track"):
            return None
        if not payload_id(track):
            return None
        return track

    @staticmethod
    def _album_id(payload: dict[str, Any]) -> str:
        album = payload.get("album")
        return str(album.get("id")) if isinstance(album, dict) and album.get("id") else ""

    def _enrich_playlist_albums(
        self, payloads: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Fetch only albums whose entry lacks the name/artist the planner needs."""
        missing: dict[str, None] = {}
        for payload in payloads:
            album = payload.get("album")
            if not isinstance(album, dict):
                continue
            identifier = album.get("id")
            if not identifier:
                continue
            if album.get("name") and album.get("artists"):
                continue
            missing[str(identifier)] = None
        if not missing:
            return {}
        identifiers = list(missing)
        if len(identifiers) == 1 or self._max_workers <= 1:
            loaded = [(identifier, self._safe_album(identifier)) for identifier in identifiers]
        else:
            with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
                loaded = list(
                    pool.map(
                        lambda identifier: (
                            identifier,
                            self._safe_album(identifier),
                        ),
                        identifiers,
                    )
                )
        return {identifier: album for identifier, album in loaded if album is not None}

    def _safe_album(self, native_id: str) -> dict[str, Any] | None:
        # Enrichment is best-effort: one unavailable or forbidden album must
        # leave that playlist entry at track level, never fail the playlist.
        try:
            return self._album_payload(native_id)
        except SpotifyCredentialsError:
            raise
        except Exception as error:
            log.debug("could not enrich spotify album %s: %s", native_id, error)
            return None

    def _parallel(
        self, items: Iterable[Any], load: Callable[[Any], list[Track]]
    ) -> list[list[Track]]:
        items = list(items)
        if len(items) <= 1 or self._max_workers <= 1:
            return [load(item) for item in items]
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            return list(pool.map(load, items))

    # -- auth and fallback --------------------------------------------
    def _with_fallback(self, method: str, *args: Any) -> Any:
        if self._degraded and self._fallback is not None:
            return getattr(self._fallback, method)(*args)
        try:
            return getattr(self, f"_{method}")(*args)
        except SpotifyCredentialsError as error:
            if self._fallback is None:
                raise
            log.warning(
                "Spotify client credentials unavailable; using the public"
                " embed metadata path: %s",
                error,
            )
            self._degraded = True
            try:
                return getattr(self._fallback, method)(*args)
            except Exception as fallback_error:
                raise SpotifyCredentialsError(
                    f"{error}; public fallback also failed: {fallback_error}"
                ) from fallback_error

    def _cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        cover = getattr(item, "cover_url", None)
        if cover:
            return cover
        identifier = item.native_id or item.id
        if isinstance(item, Artist):
            key = ("artist", identifier)
        elif isinstance(item, Album):
            key = ("album", identifier)
        elif isinstance(item, Playlist):
            key = ("playlist", identifier)
        else:
            key = ("track", identifier)
        cached = self._cache.get(key)
        if isinstance(cached, (Track, Album)):
            return cached.cover_url
        return None

    def _ensure_token(self) -> str:
        if self._token:
            return self._token
        if not self._client_id or not self._client_secret:
            raise SpotifyCredentialsError()
        response = self._retry.request(
            "POST",
            _TOKEN_URL,
            data={"grant_type": "client_credentials"},
            auth=(self._client_id, self._client_secret),
        )
        if response.status_code in (400, 401, 403):
            raise SpotifyCredentialsError(
                "Spotify rejected the client credentials"
                f" (HTTP {response.status_code}); set SPOTIFY_CLIENT_ID and"
                " SPOTIFY_CLIENT_SECRET",
                status=response.status_code,
            )
        payload = json_object(response, _TOKEN_URL)
        token = payload.get("access_token")
        if not token:
            raise SpotifyCredentialsError(
                "Spotify returned no access token; set SPOTIFY_CLIENT_ID and"
                " SPOTIFY_CLIENT_SECRET"
            )
        self._token = str(token)
        return self._token

    def _api_get(self, url: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        refreshed = False
        while True:
            token = self._ensure_token()
            response = self._retry.request(
                "GET",
                url,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
            if response.status_code == 401 and not refreshed:
                # Tokens expire after an hour; refresh once before treating
                # the credentials themselves as unusable.
                self._token = None
                refreshed = True
                params = None if "?" in url else params
                continue
            if response.status_code in (401, 403):
                raise SpotifyCredentialsError(
                    f"Spotify Web API rejected the access token"
                    f" (HTTP {response.status_code}); check SPOTIFY_CLIENT_ID and"
                    " SPOTIFY_CLIENT_SECRET",
                    status=response.status_code,
                )
            return json_object(response, url)
