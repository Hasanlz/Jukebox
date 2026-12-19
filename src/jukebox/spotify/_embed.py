"""Public Spotify embed metadata: no login, no cookie, no audio.

The embed pages expose track, album, playlist and artist names/artists and the
album's track list.  They do not expose an artist's discography; that request
raises a credential error naming the two optional environment variables rather
than scraping a logged-in page.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import httpx

from jukebox.domain import Album, Artist, Playlist, Track
from jukebox.intake import parse_url
from jukebox.spotify._common import RetryingHTTP
from jukebox.spotify._errors import SpotifyCredentialsError, SpotifyHTTPError
from jukebox.spotify._mapping import (
    artist_from_embed,
    album_from_embed,
    image_url,
    native_id as payload_id,
    playlist_from_embed,
    track_from_embed,
)

log = logging.getLogger(__name__)

_EMBED_BASE = "https://open.spotify.com/embed"
#: The public playlist embed page carries at most this many entries, with no
#: total or next link.  A larger playlist is silently truncated to this page.
_EMBED_PLAYLIST_LIMIT = 100
_NEXT_DATA = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/120 Safari/537.36"
)


def _entity_from_page(page: dict[str, Any], kind: str, identifier: str) -> dict[str, Any]:
    page_props = page.get("props", {}).get("pageProps", {})
    state = page_props.get("state") or {}
    data = state.get("data") or {}
    entity = data.get("entity") or page_props.get("entity")
    if not entity:
        raise SpotifyHTTPError(
            f"spotify {kind} {identifier} not found"
            f" (embed status {page_props.get('status')})"
        )
    return entity


class EmbedSpotify:
    """A :class:`MetadataPlatform` backed by Spotify's public embed pages."""

    name = "spotify"

    def __init__(
        self,
        http: httpx.Client | None = None,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] | None = None,
        attempts: int = 3,
        backoff: float = 0.5,
        max_workers: int = 4,
        public: Any | None = None,
    ) -> None:
        self._http = http or client or httpx.Client(
            headers={"User-Agent": _USER_AGENT},
            follow_redirects=True,
            timeout=30.0,
        )
        self._retry = RetryingHTTP(
            self._http, sleep=sleep, attempts=attempts, backoff=backoff
        )
        self._max_workers = max(1, max_workers)
        # Optional full-playlist reader (spotapi); resolved on first use so a
        # plain install never imports it and tests can inject a fake.
        self._public = public
        self._entities: dict[tuple[str, str], dict[str, Any]] = {}
        self._cache: dict[tuple[str, str], Any] = {}

    # -- contract -----------------------------------------------------
    def parse_url(self, url: str) -> tuple[str, str]:
        target = parse_url(url)
        if target.platform != self.name:
            raise ValueError(f"not a Spotify URL: {url}")
        return target.kind, target.native_id

    def track(self, native_id: str) -> Track:
        key = ("track", native_id)
        if key not in self._cache:
            self._cache[key] = track_from_embed(self._entity("track", native_id))
        return self._cache[key]

    def album(self, native_id: str) -> Album:
        key = ("album", native_id)
        if key not in self._cache:
            self._cache[key] = album_from_embed(
                self._entity("album", native_id), identifier=native_id
            )
        return self._cache[key]

    def album_tracks(self, native_id: str) -> list[Track]:
        key = ("album_tracks", native_id)
        if key in self._cache:
            return list(self._cache[key])
        entity = self._entity("album", native_id)
        album = album_from_embed(entity, identifier=native_id)
        entries = entity.get("trackList") or []
        total = len(entries)
        tracks = [
            track_from_embed(
                entry,
                album=entity,
                collection=album.title,
                index=position,
                track_total=total,
            )
            for position, entry in enumerate(entries, start=1)
            if self._entry_id(entry)
        ]
        # Embed pages omit disc numbers.  A single listing without them is disc
        # one; an entry that carries a disc keeps it.
        tracks = [
            track if track.disc_number is not None else replace(track, disc_number=1)
            for track in tracks
        ]
        self._cache[key] = tracks
        return list(tracks)

    def artist(self, native_id: str) -> Artist:
        key = ("artist", native_id)
        if key not in self._cache:
            self._cache[key] = artist_from_embed(
                self._entity("artist", native_id), identifier=native_id
            )
        return self._cache[key]

    def artist_albums(self, native_id: str) -> list[Album]:
        key = ("artist_albums", native_id)
        if key in self._cache:
            return list(self._cache[key])
        entity = self._entity("artist", native_id)
        entries = self._album_entries(entity)
        if not entries:
            raise SpotifyCredentialsError(
                "Spotify artist discographies need SPOTIFY_CLIENT_ID and"
                " SPOTIFY_CLIENT_SECRET; the public embed page has no album list"
                " and no user login is used"
            )
        albums = [
            album_from_embed(entry, identifier=payload_id(entry))
            for entry in entries
            if payload_id(entry)
        ]
        albums.sort(
            key=lambda item: (
                item.year if item.year is not None else 9999,
                (item.title or "").casefold(),
            )
        )
        self._cache[key] = albums
        return list(albums)

    def artist_tracks(self, native_id: str) -> list[Track]:
        key = ("artist_tracks", native_id)
        if key in self._cache:
            return list(self._cache[key])
        albums = self.artist_albums(native_id)

        def load(album: Album) -> list[Track]:
            return self.album_tracks(album.native_id or album.id)

        grouped = self._parallel(albums, load)
        tracks = [track for group in grouped for track in group]
        self._cache[key] = tracks
        return list(tracks)

    def playlist(self, native_id: str) -> Playlist:
        key = ("playlist", native_id)
        if key not in self._cache:
            self._cache[key] = playlist_from_embed(
                self._entity("playlist", native_id), identifier=native_id
            )
        return self._cache[key]

    def playlist_tracks(self, native_id: str) -> list[Track]:
        key = ("playlist_tracks", native_id)
        if key in self._cache:
            return list(self._cache[key])
        entity = self._entity("playlist", native_id)
        playlist = playlist_from_embed(entity, identifier=native_id)
        entries = entity.get("trackList") or []
        if len(entries) >= _EMBED_PLAYLIST_LIMIT:
            paged = self._paged_playlist(native_id, playlist.title)
            if paged is not None and len(paged) >= len(entries):
                log.info(
                    "spotify playlist %s: read all %d tracks through spotapi",
                    native_id,
                    len(paged),
                )
                self._cache[key] = paged
                return list(paged)
            log.warning(
                "spotify playlist %s: the public embed page exposes at most"
                " %d tracks and could not page past them; install the"
                " big-playlists extra (spotapi) or set SPOTIFY_CLIENT_ID and"
                " SPOTIFY_CLIENT_SECRET to read a longer playlist",
                native_id,
                _EMBED_PLAYLIST_LIMIT,
            )
        tracks = [
            track_from_embed(
                entry,
                collection=playlist.title,
            )
            for entry in entries
            if self._entry_id(entry)
        ]
        self._cache[key] = tracks
        return list(tracks)

    def _paged_playlist(
        self, native_id: str, collection: str | None
    ) -> list[Track] | None:
        """All tracks through the optional spotapi reader, or ``None``."""

        adapter = self._public
        if adapter is None:
            from jukebox.spotify._public import PublicSpotify

            adapter = PublicSpotify()
            self._public = adapter
        try:
            return adapter.playlist_tracks(native_id, collection=collection)
        except Exception as error:  # noqa: BLE001 - optional backend boundary
            log.debug("could not page spotify playlist %s: %s", native_id, error)
            return None

    def cover_url(self, item: Track | Album | Artist | Playlist) -> str | None:
        cover = getattr(item, "cover_url", None)
        if cover:
            return cover
        identifier = item.native_id or item.id
        if isinstance(item, Artist):
            kind = "artist"
        elif isinstance(item, Playlist):
            kind = "playlist"
        elif isinstance(item, Album):
            kind = "album"
        else:
            kind = "track"
        cached = self._cache.get((kind, identifier))
        if isinstance(cached, (Track, Album)):
            return cached.cover_url
        entity = self._entities.get((kind, identifier))
        if entity is not None:
            return image_url(entity.get("coverArt") or entity.get("images"))
        return None

    # -- internals ----------------------------------------------------
    def _entry_id(self, entry: dict[str, Any]) -> str:
        uri = str(entry.get("uri") or "").strip()
        if uri:
            if not uri.startswith("spotify:track:"):
                return ""
            identifier = uri[len("spotify:track:") :]
            return identifier if identifier and ":" not in identifier else ""
        if (
            entry.get("isLocal")
            or entry.get("is_local")
            or entry.get("isEpisode")
            or entry.get("is_episode")
        ):
            return ""
        kind = entry.get("type") or entry.get("__typename") or entry.get("kind")
        if kind is not None and str(kind).strip().lower() not in ("", "track"):
            return ""
        return payload_id(entry)

    @staticmethod
    def _album_entries(entity: dict[str, Any]) -> list[dict[str, Any]]:
        for key in ("albums", "albumList", "discography", "releases", "releaseList"):
            value = entity.get(key)
            if isinstance(value, dict):
                value = value.get("items") or value.get("albums") or value.get("releases")
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []

    def _parallel(
        self, items: Iterable[Any], load: Callable[[Any], list[Track]]
    ) -> list[list[Track]]:
        items = list(items)
        if len(items) <= 1 or self._max_workers <= 1:
            return [load(item) for item in items]
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            return list(pool.map(load, items))

    def _entity(self, kind: str, identifier: str) -> dict[str, Any]:
        key = (kind, identifier)
        cached = self._entities.get(key)
        if cached is not None:
            return cached
        url = f"{_EMBED_BASE}/{kind}/{identifier}"
        response = self._retry.request("GET", url)
        if response.status_code >= 400:
            raise SpotifyHTTPError(
                f"embed {kind} {identifier} failed: HTTP {response.status_code}",
                status=response.status_code,
                url=url,
            )
        text = response.text
        page: Any
        stripped = text.lstrip()
        if stripped.startswith("{"):
            try:
                page = json.loads(stripped)
            except ValueError as error:
                raise SpotifyHTTPError(
                    f"invalid embed JSON for {kind} {identifier}", url=url
                ) from error
        else:
            match = _NEXT_DATA.search(text)
            if match is None:
                raise SpotifyHTTPError(
                    f"no embed metadata for spotify {kind} {identifier}", url=url
                )
            try:
                page = json.loads(match.group(1))
            except ValueError as error:
                raise SpotifyHTTPError(
                    f"invalid embed JSON for {kind} {identifier}", url=url
                ) from error
        if not isinstance(page, dict):
            raise SpotifyHTTPError(
                f"unexpected embed payload for {kind} {identifier}", url=url
            )
        entity = _entity_from_page(page, kind, identifier)
        self._entities[key] = entity
        return entity
