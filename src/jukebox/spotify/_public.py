"""Full-playlist metadata through the optional ``spotapi`` package.

Spotify's public embed page stops at 100 playlist entries.  ``spotapi``
(the library the pre-rename tool used for this) reads the same public
catalogue through an anonymous session, with no client id, secret or login,
and pages until the playlist ends.

It is an optional dependency: import it lazily so a plain install keeps the
embed path and only a big-playlist run needs ``pip install -e .[big-playlists]``.
"""

from __future__ import annotations

from typing import Any

from jukebox.domain import Track
from jukebox.spotify._mapping import image_url, release_year

PLATFORM = "spotify"


def _profile_names(value: Any) -> list[str]:
    """Names from a spotapi ``artists``/``{items: [...]}`` block."""
    items = value.get("items") if isinstance(value, dict) else value
    if not isinstance(items, list):
        return []
    names: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        profile = item.get("profile")
        name = (profile or item).get("name") if isinstance(profile or item, dict) else None
        if name:
            names.append(str(name))
    return names


def _release(album: dict[str, Any]) -> Any:
    date = album.get("date")
    if isinstance(date, dict):
        return date.get("isoString") or date.get("year")
    return date


def _album_of(union: dict[str, Any]) -> dict[str, Any]:
    album = union.get("albumOfTrack")
    return album if isinstance(album, dict) else {}


def track_from_public(
    entry: dict[str, Any], *, collection: str | None = None
) -> Track | None:
    """One ``itemV2`` entry, or ``None`` for an episode/local/unavailable item."""

    wrapper = entry.get("itemV2")
    union = (wrapper or {}).get("data") if isinstance(wrapper, dict) else None
    if not isinstance(union, dict) or union.get("__typename") not in (None, "Track"):
        return None
    uri = str(union.get("uri") or "")
    if not uri.startswith("spotify:track:"):
        return None
    identifier = uri.rsplit(":", 1)[-1]
    if not identifier:
        return None
    album = _album_of(union)
    album_artists = _profile_names(album.get("artists"))
    artists = _profile_names(union.get("artists"))
    duration = union.get("trackDuration")
    milliseconds = duration.get("totalMilliseconds") if isinstance(duration, dict) else None
    return Track(
        id=identifier,
        title=str(union.get("name") or ""),
        artist=", ".join(artists),
        album=str(album.get("name") or "") or None,
        track_number=union.get("trackNumber"),
        duration_seconds=(
            int(milliseconds) // 1000
            if isinstance(milliseconds, (int, float)) and milliseconds >= 0
            else None
        ),
        collection=collection,
        album_artist=album_artists[0] if album_artists else None,
        platform=PLATFORM,
        native_id=identifier,
        year=release_year(_release(album)),
        disc_number=union.get("discNumber"),
        cover_url=image_url(album.get("coverArt")),
    )


class PublicSpotify:
    """Anonymous full-playlist reader backed by ``spotapi``."""

    def playlist_tracks(
        self, native_id: str, *, collection: str | None = None
    ) -> list[Track]:
        from spotapi import Public

        tracks: list[Track] = []
        for batch in Public.playlist_info(native_id):
            if not isinstance(batch, dict):
                continue
            for entry in batch.get("items") or []:
                if not isinstance(entry, dict):
                    continue
                track = track_from_public(entry, collection=collection)
                if track is not None:
                    tracks.append(track)
        return tracks
