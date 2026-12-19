"""Convert Spotify JSON into the torrent-native domain objects.

Two payload families exist: the Web API's full objects and the public embed
page's smaller ``entity``/``trackList`` shape.  Keeping the conversion here
means both adapters make the same decisions about album artists, disc numbers,
release years and image sizes.
"""

from __future__ import annotations

from typing import Any

from jukebox.domain import Album, Artist, Playlist, Track

PLATFORM = "spotify"


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _items(value: Any) -> list[Any]:
    if isinstance(value, dict):
        value = value.get("items")
    return value if isinstance(value, list) else []


def artist_names(value: Any) -> list[str]:
    """Names from a Spotify artist list, tolerating string and nested shapes."""
    names: list[str] = []
    for item in _items(value):
        if isinstance(item, str):
            name = _text(item)
        else:
            name = _text(_mapping(item).get("name"))
        if name:
            names.append(name)
    return names


def _first_name(value: Any) -> str:
    names = artist_names(value)
    return names[0] if names else ""


def _all_artists(value: Any) -> str:
    names = artist_names(value)
    return ", ".join(names)


def release_year(value: Any) -> int | None:
    """First four digits of a Spotify release date, or a bare year."""
    if isinstance(value, int):
        return value
    text = _text(value)
    if not text:
        return None
    digits = "".join(ch for ch in text[:4] if ch.isdigit())
    return int(digits) if len(digits) == 4 else None


def image_url(value: Any) -> str | None:
    """Largest image from ``images`` or embed ``coverArt.sources``."""
    if isinstance(value, dict) and "sources" in value:
        value = value.get("sources")
    if not isinstance(value, list):
        return None
    best: tuple[int, str] | None = None
    for image in value:
        if not isinstance(image, dict):
            continue
        url = _text(image.get("url"))
        if not url:
            continue
        width = image.get("width")
        score = int(width) if isinstance(width, (int, float)) else 0
        if best is None or score >= best[0]:
            best = (score, url)
    return best[1] if best else None


_URI_ENTITY_TYPES = frozenset({"track", "album", "artist", "playlist"})


def native_id(payload: dict[str, Any]) -> str:
    uri = _text(payload.get("uri")) or ""
    uri_identifier = ""
    if uri.startswith("spotify:"):
        parts = uri.split(":")
        if (
            len(parts) != 3
            or parts[1] not in _URI_ENTITY_TYPES
            or not parts[2]
        ):
            return ""
        uri_identifier = parts[2]
    value = payload.get("id")
    if value:
        return str(value)
    return uri_identifier


def duration_seconds(value: Any) -> int | None:
    if value is None:
        return None
    try:
        milliseconds = int(value)
    except (TypeError, ValueError):
        return None
    return milliseconds // 1000 if milliseconds >= 0 else None


def _album_of(payload: dict[str, Any]) -> dict[str, Any]:
    return _mapping(payload.get("album"))


def _external_isrc(payload: dict[str, Any]) -> str | None:
    external = _mapping(payload.get("external_ids"))
    return _text(external.get("isrc")) or _text(payload.get("isrc"))


def track_from_web(
    payload: dict[str, Any],
    *,
    album: dict[str, Any] | None = None,
    collection: str | None = None,
    track_total: int | None = None,
    disc_number: int | None = None,
    track_number: int | None = None,
) -> Track:
    """One full Web API track object."""
    album_payload = album if album is not None else _album_of(payload)
    album_title = _text(album_payload.get("name"))
    album_artist = _first_name(album_payload.get("artists"))
    identifier = native_id(payload)
    return Track(
        id=identifier,
        title=_text(payload.get("name")) or "",
        artist=_all_artists(payload.get("artists")),
        album=album_title,
        track_number=(
            track_number
            if track_number is not None
            else payload.get("track_number")
        ),
        duration_seconds=duration_seconds(payload.get("duration_ms")),
        collection=collection or album_title,
        track_total=(
            track_total
            if track_total is not None
            else album_payload.get("total_tracks")
        ),
        album_artist=album_artist or None,
        platform=PLATFORM,
        native_id=identifier,
        year=release_year(album_payload.get("release_date")),
        disc_number=(
            disc_number
            if disc_number is not None
            else payload.get("disc_number")
        ),
        isrc=_external_isrc(payload),
        cover_url=image_url(album_payload.get("images"))
        or image_url(payload.get("images")),
    )


def track_from_embed(
    entry: dict[str, Any],
    *,
    album: dict[str, Any] | None = None,
    collection: str | None = None,
    index: int | None = None,
    track_total: int | None = None,
) -> Track:
    """One embed ``trackList`` entry or embed track entity.

    Embed pages predate the Web API's field names, so both ``duration`` and
    ``duration_ms``/``durationMs`` are accepted.  Missing disc/track numbers
    are filled from the entity's own fields or the position in the list.
    """
    album_payload = album or {}
    identifier = native_id(entry)
    album_title = _text(album_payload.get("name")) or _text(entry.get("album"))
    fallback_artist = _text(entry.get("subtitle")) or ""
    names = artist_names(entry.get("artists"))
    artist = ", ".join(names) if names else fallback_artist
    album_artist = _first_name(album_payload.get("artists")) or artist or None
    number = entry.get("trackNumber")
    if number is None:
        number = entry.get("track_number")
    if number is None and index is not None:
        number = index
    disc = entry.get("discNumber")
    if disc is None:
        disc = entry.get("disc_number")
    duration = entry.get("duration")
    if duration is None:
        duration = entry.get("duration_ms")
    if duration is None:
        duration = entry.get("durationMs")
    release = (
        album_payload.get("releaseDate")
        or album_payload.get("release_date")
        or entry.get("releaseDate")
    )
    if isinstance(release, dict):
        release = release.get("isoString") or release.get("year")
    cover = image_url(album_payload.get("coverArt") or album_payload.get("images"))
    if cover is None:
        cover = image_url(entry.get("coverArt") or entry.get("images"))
    total = track_total
    if total is None:
        total = album_payload.get("total_tracks")
    if total is None:
        track_list = album_payload.get("trackList")
        if isinstance(track_list, list):
            total = len(track_list)
    return Track(
        id=identifier,
        title=_text(entry.get("name")) or _text(entry.get("title")) or "",
        artist=artist,
        album=album_title,
        track_number=number,
        duration_seconds=duration_seconds(duration),
        collection=collection or album_title,
        track_total=total,
        album_artist=album_artist,
        platform=PLATFORM,
        native_id=identifier,
        year=release_year(release),
        disc_number=disc,
        isrc=_external_isrc(entry),
        cover_url=cover,
    )


def album_from_web(payload: dict[str, Any]) -> Album:
    identifier = native_id(payload)
    artists = payload.get("artists")
    tracks = _mapping(payload.get("tracks"))
    total = payload.get("total_tracks")
    if total is None:
        total = tracks.get("total")
    return Album(
        id=identifier,
        title=_text(payload.get("name")) or "",
        artist=_all_artists(artists),
        tracks_count=total,
        year=release_year(payload.get("release_date")),
        album_artist=_first_name(artists) or None,
        release_type=_text(payload.get("album_type")),
        cover_url=image_url(payload.get("images")),
        platform=PLATFORM,
        native_id=identifier,
    )


def album_from_embed(entity: dict[str, Any], *, identifier: str) -> Album:
    artists = entity.get("artists")
    if not artists:
        subtitle = _text(entity.get("subtitle"))
        artists = [{"name": subtitle}] if subtitle else []
    track_list = entity.get("trackList")
    total = entity.get("totalTracks") or entity.get("total_tracks")
    if total is None and isinstance(track_list, list):
        total = len(track_list)
    release = entity.get("releaseDate") or entity.get("release_date")
    if isinstance(release, dict):
        release = release.get("isoString") or release.get("year")
    return Album(
        id=identifier,
        title=_text(entity.get("name")) or _text(entity.get("title")) or "",
        artist=_all_artists(artists),
        tracks_count=total,
        year=release_year(release),
        album_artist=_first_name(artists) or None,
        release_type=_text(entity.get("type")) or _text(entity.get("albumType")),
        cover_url=image_url(entity.get("coverArt") or entity.get("images")),
        platform=PLATFORM,
        native_id=identifier,
    )


def playlist_from_web(payload: dict[str, Any]) -> Playlist:
    identifier = native_id(payload)
    tracks = _mapping(payload.get("tracks"))
    total = tracks.get("total")
    if total is None:
        total = len(_items(tracks))
    return Playlist(
        id=identifier,
        title=_text(payload.get("name")) or "",
        platform=PLATFORM,
        native_id=identifier,
        track_count=total,
        url=_text((_mapping(payload.get("external_urls"))).get("spotify")),
    )


def playlist_from_embed(entity: dict[str, Any], *, identifier: str) -> Playlist:
    track_list = entity.get("trackList")
    total = entity.get("totalTracks") or entity.get("total_tracks")
    if total is None and isinstance(track_list, list):
        total = len(track_list)
    return Playlist(
        id=identifier,
        title=_text(entity.get("name")) or _text(entity.get("title")) or "",
        platform=PLATFORM,
        native_id=identifier,
        track_count=total,
    )


def artist_from_web(payload: dict[str, Any]) -> Artist:
    identifier = native_id(payload)
    return Artist(
        id=identifier,
        name=_text(payload.get("name")) or "",
        platform=PLATFORM,
        native_id=identifier,
        url=_text(_mapping(payload.get("external_urls")).get("spotify")),
    )


def artist_from_embed(entity: dict[str, Any], *, identifier: str) -> Artist:
    return Artist(
        id=identifier,
        name=_text(entity.get("name")) or _text(entity.get("title")) or "",
        platform=PLATFORM,
        native_id=identifier,
    )
