"""The URL intake router.

``route`` answers where a URL points.  ``collect`` resolves a mixed list of
URLs through registered metadata adapters and returns one normalized result:
every item's metadata, every expanded track, album provenance for an artist,
and explicit failures for whatever could not be read.

No streaming, credential or subscription code is reachable from this module.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace

import httpx

from qobuz_downloader.domain import Album, Artist, Playlist, Track
from qobuz_downloader.intake._model import (
    AlbumTracks,
    IntakeFailure,
    IntakeItem,
    IntakeResult,
)
from qobuz_downloader.intake._protocol import MetadataPlatform
from qobuz_downloader.intake._registry import REGISTRY, PlatformRegistry
from qobuz_downloader.intake._urls import Route, route

Platforms = Mapping[str, MetadataPlatform] | PlatformRegistry


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _detail(error: Exception) -> str:
    message = str(error).strip()
    return message or type(error).__name__


def _native_id(track: Track) -> str:
    if track.native_id:
        return track.native_id
    platform = track.platform
    if platform and track.id.startswith(f"{platform}:"):
        return track.id.split(":", 1)[1]
    return track.id


def _normalize_album(
    album: Album, *, platform: str, native_id: str
) -> Album:
    return replace(
        album,
        platform=album.platform or platform,
        native_id=album.native_id or native_id,
        title=(album.title or "").strip(),
        artist=(album.artist or "").strip(),
        album_artist=_clean_optional(album.album_artist),
        cover_url=_clean_optional(album.cover_url),
    )


def _normalize_artist(
    artist: Artist, *, platform: str, native_id: str, url: str
) -> Artist:
    return replace(
        artist,
        platform=artist.platform or platform,
        native_id=artist.native_id or native_id,
        url=artist.url or url,
    )


def _normalize_playlist(
    playlist: Playlist, *, platform: str, native_id: str, url: str
) -> Playlist:
    return replace(
        playlist,
        platform=playlist.platform or platform,
        native_id=playlist.native_id or native_id,
        url=playlist.url or url,
        title=(playlist.title or "").strip(),
    )


def _normalize_track(
    track: Track,
    *,
    platform: str,
    native_id: str | None = None,
    album: Album | None = None,
    collection: str | None = None,
    default_disc: int | None = None,
) -> Track:
    """Fill provenance and album context without inventing identity.

    A playlist entry with no album keeps ``album=None``; the empty string is
    never used as a sentinel.  Album and artist expansions do fill missing
    album fields from the album object, and a single-disc album defaults the
    disc number to 1 because that is the platform's own numbering, not a
    guess about the release.
    """
    album_title = _clean_optional(track.album)
    album_artist = _clean_optional(track.album_artist)
    year = track.year
    cover = _clean_optional(track.cover_url)
    track_total = track.track_total

    if album is not None:
        album_title = album_title or _clean_optional(album.title)
        album_artist = (
            album_artist
            or _clean_optional(album.album_artist)
            or _clean_optional(album.artist)
        )
        year = year if year is not None else album.year
        cover = cover or _clean_optional(album.cover_url)
        track_total = (
            track_total if track_total is not None else album.tracks_count
        )

    disc_number = track.disc_number
    if disc_number is None and default_disc is not None:
        disc_number = default_disc

    return replace(
        track,
        album=album_title,
        album_artist=album_artist,
        collection=_clean_optional(collection) or _clean_optional(track.collection),
        platform=track.platform or platform,
        native_id=native_id or _native_id(track),
        year=year,
        disc_number=disc_number,
        track_total=track_total,
        isrc=_clean_optional(track.isrc),
        cover_url=cover,
    )


def _album_tracks(
    adapter: MetadataPlatform, album: Album, native_id: str
) -> list[Track]:
    """Tracks for one album, accepting adapters that embed them on Album."""
    method = getattr(adapter, "album_tracks", None)
    if callable(method):
        return list(method(native_id))
    embedded = getattr(album, "tracks", None)
    if embedded:
        return list(embedded)
    raise AttributeError(f"{adapter.name} cannot list tracks for album {native_id}")


def _safe_cover(
    adapter: MetadataPlatform, item: Track | Album
) -> str | None:
    method = getattr(adapter, "cover_url", None)
    if not callable(method):
        return None
    try:
        return _clean_optional(method(item))
    except Exception:
        return None


def _resolve_track(
    adapter: MetadataPlatform, route: Route, url: str
) -> tuple[IntakeItem, list[IntakeFailure]]:
    track = _normalize_track(
        adapter.track(route.native_id),
        platform=route.platform,
        native_id=route.native_id,
    )
    if track.cover_url is None:
        track = replace(track, cover_url=_safe_cover(adapter, track))
    item = IntakeItem(
        url=url,
        platform=route.platform,
        kind=route.kind,
        native_id=route.native_id,
        metadata=track,
        tracks=[track],
    )
    return item, []


def _resolve_album(
    adapter: MetadataPlatform, route: Route, url: str
) -> tuple[IntakeItem, list[IntakeFailure]]:
    album = _normalize_album(
        adapter.album(route.native_id),
        platform=route.platform,
        native_id=route.native_id,
    )
    if album.cover_url is None:
        album = replace(album, cover_url=_safe_cover(adapter, album))
    tracks = [
        _normalize_track(
            track,
            platform=route.platform,
            album=album,
            collection=album.title,
            default_disc=1,
        )
        for track in _album_tracks(adapter, album, route.native_id)
    ]
    item = IntakeItem(
        url=url,
        platform=route.platform,
        kind=route.kind,
        native_id=route.native_id,
        metadata=album,
        tracks=tracks,
    )
    return item, []


def _resolve_artist(
    adapter: MetadataPlatform, route: Route, url: str
) -> tuple[IntakeItem, list[IntakeFailure]]:
    artist = _normalize_artist(
        adapter.artist(route.native_id),
        platform=route.platform,
        native_id=route.native_id,
        url=url,
    )
    albums = adapter.artist_albums(route.native_id)
    groups: list[AlbumTracks] = []
    failures: list[IntakeFailure] = []

    for album_meta in albums:
        album = _normalize_album(
            album_meta,
            platform=route.platform,
            native_id=album_meta.native_id or album_meta.id,
        )
        album_id = album.native_id or album.id
        try:
            raw_tracks = _album_tracks(adapter, album, album_id)
        except Exception as error:
            # One broken album must not abort the rest of the discography.
            failures.append(
                IntakeFailure(
                    url=url,
                    detail=f"{album.title or album_id}: {_detail(error)}",
                    platform=route.platform,
                    kind="album",
                    native_id=album_id,
                )
            )
            continue
        tracks = [
            _normalize_track(
                track,
                platform=route.platform,
                album=album,
                collection=album.title,
                default_disc=1,
            )
            for track in raw_tracks
        ]
        groups.append(AlbumTracks(album=album, tracks=tracks))

    item = IntakeItem(
        url=url,
        platform=route.platform,
        kind=route.kind,
        native_id=route.native_id,
        metadata=artist,
        tracks=[track for group in groups for track in group.tracks],
        albums=groups,
    )
    return item, failures


def _resolve_playlist(
    adapter: MetadataPlatform, route: Route, url: str
) -> tuple[IntakeItem, list[IntakeFailure]]:
    playlist = _normalize_playlist(
        adapter.playlist(route.native_id),
        platform=route.platform,
        native_id=route.native_id,
        url=url,
    )
    # Preserve order and duplicates: this is a list comprehension, not a set.
    tracks = [
        _normalize_track(
            track,
            platform=route.platform,
            collection=playlist.title,
        )
        for track in adapter.playlist_tracks(route.native_id)
    ]
    item = IntakeItem(
        url=url,
        platform=route.platform,
        kind=route.kind,
        native_id=route.native_id,
        metadata=playlist,
        tracks=tracks,
    )
    return item, []


def _resolve(
    adapter: MetadataPlatform, route: Route, url: str
) -> tuple[IntakeItem, list[IntakeFailure]]:
    if route.kind == "track":
        return _resolve_track(adapter, route, url)
    if route.kind == "album":
        return _resolve_album(adapter, route, url)
    if route.kind == "artist":
        return _resolve_artist(adapter, route, url)
    if route.kind == "playlist":
        return _resolve_playlist(adapter, route, url)
    raise ValueError(f"unsupported item kind: {route.kind}")


def _adapters(
    platforms: Platforms | MetadataPlatform | None,
) -> dict[str, MetadataPlatform]:
    if platforms is None:
        return REGISTRY.snapshot()
    if isinstance(platforms, PlatformRegistry):
        return platforms.snapshot()
    if isinstance(platforms, Mapping):
        return dict(platforms)
    # A single adapter is convenient for tests and one-platform callers.
    return {platforms.name: platforms}


def collect(
    urls: str | Iterable[str],
    platforms: Platforms | MetadataPlatform | None = None,
    *,
    client: httpx.Client | None = None,
    resolver: Callable[[str], str] | None = None,
) -> IntakeResult:
    """Resolve one URL or a mixed list of URLs into normalized metadata.

    A failure is recorded on the result and the remaining URLs still run.
    ``platforms`` defaults to the global registry; pass a mapping (or one
    adapter) to keep a run isolated.
    """
    if isinstance(urls, str):
        urls = [urls]
    adapters = _adapters(platforms)
    items: list[IntakeItem] = []
    failures: list[IntakeFailure] = []

    for url in urls:
        try:
            target = route(url, client=client, resolver=resolver)
        except Exception as error:
            failures.append(IntakeFailure(url=url, detail=_detail(error)))
            continue

        adapter = adapters.get(target.platform)
        if adapter is None:
            failures.append(
                IntakeFailure(
                    url=url,
                    detail=f"no {target.platform} metadata adapter registered",
                    platform=target.platform,
                    kind=target.kind,
                    native_id=target.native_id,
                )
            )
            continue

        try:
            item, item_failures = _resolve(adapter, target, url)
        except Exception as error:
            failures.append(
                IntakeFailure(
                    url=url,
                    detail=_detail(error),
                    platform=target.platform,
                    kind=target.kind,
                    native_id=target.native_id,
                )
            )
            continue

        items.append(item)
        failures.extend(item_failures)

    return IntakeResult(items=items, failures=failures)
