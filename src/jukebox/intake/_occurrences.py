"""Turn resolved intake items into queue-v2 wanted occurrences.

Both the CLI and the TUI use this module so a pasted URL produces exactly the
same occurrence identity (and therefore the same acquisition grouping)
whichever front end asked for it.
"""

from __future__ import annotations

from collections import Counter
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
    disambiguator: str | None = None,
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
        disambiguator=disambiguator,
    )


def _album_occurrences(
    tracks: list[Track],
    *,
    album_id: str,
    album_title: str | None,
    source_url: str,
    start: int = 1,
) -> list[WantedOccurrence]:
    prepared = [
        (
            position,
            track
            if track.track_number is not None
            else replace(track, track_number=position),
        )
        for position, track in enumerate(tracks, start=start)
    ]
    occurrences = [
        _album_occurrence(
            track,
            album_id=album_id,
            album_title=album_title,
            source_url=source_url,
            position=position,
        )
        for position, track in prepared
    ]
    duplicates = Counter(occurrence.key for occurrence in occurrences)
    if any(count > 1 for count in duplicates.values()):
        # Duplicate track numbers (or discs collapsed to one) would otherwise
        # make add_occurrences treat the second track as a duplicate row.
        rebuilt: list[WantedOccurrence] = []
        for (position, track), occurrence in zip(prepared, occurrences):
            if duplicates[occurrence.key] > 1:
                token = track.native_id or track.id or "track"
                occurrence = _album_occurrence(
                    track,
                    album_id=album_id,
                    album_title=album_title,
                    source_url=source_url,
                    position=position,
                    disambiguator=f"{token}:{position}",
                )
            rebuilt.append(occurrence)
        occurrences = rebuilt
    return occurrences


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
            occurrences.extend(
                _album_occurrences(
                    list(group.tracks),
                    album_id=album_id,
                    album_title=album.title,
                    source_url=item.url,
                )
            )
        return occurrences

    if item.kind in {"album", "artist"}:
        album_title = getattr(item.metadata, "title", None)
        return _album_occurrences(
            list(item.tracks),
            album_id=item.native_id,
            album_title=album_title,
            source_url=item.url,
        )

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
