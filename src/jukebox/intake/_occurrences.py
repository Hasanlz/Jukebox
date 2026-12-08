"""Turn resolved intake items into queue-v2 wanted occurrences.

Both the CLI and the TUI use this module so a pasted URL produces exactly the
same occurrence identity (and therefore the same acquisition grouping)
whichever front end asked for it.
"""

from __future__ import annotations

from dataclasses import replace

from jukebox.domain import Track
from jukebox.intake._model import IntakeItem
from jukebox.queue._model import WantedOccurrence

__all__ = ["occurrences_for"]


def _album_occurrence(
    track: Track,
    *,
    album_id: str,
    album_title: str | None,
    source_url: str,
    position: int,
) -> WantedOccurrence:
    if track.track_number is None:
        # Platforms occasionally omit the number; use the album position so
        # two unnamed tracks cannot collapse onto one queue key.
        track = replace(track, track_number=position)
    return WantedOccurrence.album_track(
        track,
        album_native_id=album_id,
        album_title=album_title,
        source_url=source_url,
    )


def occurrences_for(item: IntakeItem) -> list[WantedOccurrence]:
    """Turn one resolved URL into queue occurrences, preserving provenance."""

    if item.kind == "track":
        if not item.tracks and isinstance(item.metadata, Track):
            return [
                WantedOccurrence.direct(item.metadata, source_url=item.url)
            ]
        return [
            WantedOccurrence.direct(track, source_url=item.url)
            for track in item.tracks
        ]

    if item.kind == "artist" and item.albums:
        occurrences: list[WantedOccurrence] = []
        for group in item.albums:
            album = group.album
            album_id = album.native_id or album.id
            for position, track in enumerate(group.tracks, start=1):
                occurrences.append(
                    _album_occurrence(
                        track,
                        album_id=album_id,
                        album_title=album.title,
                        source_url=item.url,
                        position=position,
                    )
                )
        return occurrences

    if item.kind in {"album", "artist"}:
        album_title = getattr(item.metadata, "title", None)
        return [
            _album_occurrence(
                track,
                album_id=item.native_id,
                album_title=album_title,
                source_url=item.url,
                position=position,
            )
            for position, track in enumerate(item.tracks, start=1)
        ]

    # Playlist: the ordinal is the playlist position, duplicates retained.
    # Carry the playlist length in ``track_total`` so naming can pad every
    # position to the width the playlist needs (1122 tracks -> 0001..1122).
    playlist_title = getattr(item.metadata, "title", None)
    total = len(item.tracks)
    return [
        WantedOccurrence.playlist_entry(
            replace(track, track_total=total),
            playlist_native_id=item.native_id,
            ordinal=position,
            playlist_title=playlist_title,
            source_url=item.url,
        )
        for position, track in enumerate(item.tracks, start=1)
    ]
