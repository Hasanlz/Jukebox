"""Turn wanted occurrences into the smallest set of acquisitions to download.

This module is deliberately pure: no HTTP, no clock, no filesystem.  Given the
occurrences the intake adapters queued, :func:`plan` decides *what* the
orchestrator should search for.  The orchestrator (``_acquire.py``) owns the
side effects.

Grouping rules (spec "Acquisition planning"):

* occurrences sharing a normalized ``(album artist, album)`` are one
  acquisition, even when they came from different playlists or an artist
  expansion;
* an album URL (:class:`~qobuz_downloader.queue._model.OccurrenceKind.ALBUM_TRACK`)
  or two-or-more tracks from the same album prefer an album pack;
* a lone direct/playlist track with album metadata is a track acquisition, but
  the matcher may still select an album pack for it;
* a track without album metadata is always a track acquisition;
* playlist order (the input order) is preserved, and each occurrence keeps its
  ``position`` so naming can use it.

Completed occurrences are never downloaded again.  ``limit`` caps the number
of *track downloads* in this plan, not the metadata already collected: the
remaining occurrences stay pending in the queue for the next run.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from qobuz_downloader.queue._model import (
    Acquisition,
    OccurrenceKind,
    State,
    WantedOccurrence,
    acquisition_id,
    direct_key,
)

__all__ = ["AcquisitionPlan", "plan"]


@dataclass(frozen=True, slots=True)
class AcquisitionPlan:
    """One acquisition plus the occurrences it is meant to satisfy.

    ``skipped`` holds occurrences of the same album that were already complete
    before planning; they are carried for reporting but never downloaded
    again.  ``deferred`` holds occurrences left pending because ``--limit``
    stopped this run.
    """

    acquisition: Acquisition
    occurrences: tuple[WantedOccurrence, ...] = ()
    skipped: tuple[WantedOccurrence, ...] = ()
    deferred: tuple[WantedOccurrence, ...] = ()

    # Convenience accessors so callers do not have to reach through
    # ``acquisition`` for the common display fields.
    @property
    def id(self) -> str:
        return self.acquisition.id

    @property
    def key(self) -> str:
        return self.acquisition.key

    @property
    def title(self) -> str:
        return self.acquisition.title

    @property
    def artist(self) -> str:
        return self.acquisition.artist

    @property
    def kind(self) -> str:
        return self.acquisition.kind

    @property
    def album(self) -> str | None:
        return self.acquisition.album

    @property
    def wanted(self) -> tuple[WantedOccurrence, ...]:
        """Alias used by some callers/tests; identical to ``occurrences``."""

        return self.occurrences

    @property
    def tracks(self) -> tuple[WantedOccurrence, ...]:
        return self.occurrences

    @property
    def is_album(self) -> bool:
        return self.acquisition.kind == "album"


def plan(
    occurrences: Iterable[WantedOccurrence],
    limit: int | None = None,
    *,
    include_complete: bool = False,
) -> list[AcquisitionPlan]:
    """Group occurrences into acquisition plans in first-seen order.

    ``limit`` is a maximum number of occurrences (tracks) scheduled for this
    run.  A group larger than the remaining budget is truncated; the rest is
    reported on ``AcquisitionPlan.deferred`` and remains pending in the queue.
    A limit of ``0`` returns no plans, and a negative limit behaves like zero.

    ``include_complete`` exists for callers that want a report of already
    complete albums (e.g. a dry-run summary).  It never puts complete
    occurrences into ``plan.occurrences``; they are always in ``skipped``.
    """

    groups: dict[str, list[WantedOccurrence]] = {}
    for occurrence in occurrences:
        groups.setdefault(_group_key(occurrence), []).append(occurrence)

    if limit is not None and limit <= 0:
        return []

    plans: list[AcquisitionPlan] = []
    remaining = None if limit is None else int(limit)

    for key, group in groups.items():
        active = [item for item in group if item.status is not State.COMPLETE]
        skipped = tuple(item for item in group if item.status is State.COMPLETE)

        if not active:
            if include_complete:
                plans.append(
                    AcquisitionPlan(
                        acquisition=_acquisition(key, group, active or group),
                        occurrences=(),
                        skipped=skipped,
                    )
                )
            continue

        if remaining is not None and remaining <= 0:
            # Everything not planned already stays pending; recording it on a
            # synthetic plan would imply work this run.  The caller can ask
            # the queue for the remaining pending rows.
            continue

        selected = active if remaining is None else active[:remaining]
        deferred = () if remaining is None else tuple(active[len(selected) :])
        if remaining is not None:
            remaining -= len(selected)

        acquisition = _acquisition(key, group, selected)
        plans.append(
            AcquisitionPlan(
                acquisition=acquisition,
                occurrences=tuple(selected),
                skipped=skipped,
                deferred=deferred,
            )
        )

    return plans


def _group_key(occurrence: WantedOccurrence) -> str:
    """Stable group key; album groups win over occurrence identity."""

    if occurrence.album_group:
        return occurrence.album_group
    if occurrence.kind is OccurrenceKind.TRACK:
        # The same direct track requested twice is one track download.
        return direct_key(occurrence.platform, occurrence.native_id)
    return occurrence.key


def _acquisition(
    key: str,
    group: list[WantedOccurrence],
    active: list[WantedOccurrence],
) -> Acquisition:
    first = (active or group)[0]
    track = first.track
    album_kind = _is_album_group(group, active)
    album_artist = (track.album_artist or track.artist or "").strip()
    if album_kind:
        title = (track.album or track.title or "").strip()
        artist = album_artist
    else:
        title = (track.title or track.album or "").strip()
        artist = (track.artist or album_artist or "").strip()

    return Acquisition(
        id=acquisition_id(key),
        key=key,
        title=title or track.title,
        artist=artist or track.artist,
        kind="album" if album_kind else "track",
        album=track.album,
        year=track.year,
        platform=first.platform,
        native_id=first.native_id,
        alternate_albums=tuple(track.alternate_albums or ()),
    )


def _is_album_group(
    group: list[WantedOccurrence], active: list[WantedOccurrence]
) -> bool:
    if any(item.kind is OccurrenceKind.ALBUM_TRACK for item in group):
        # An album URL asks for the album even when it happened to contain a
        # single track (a single, an interlude, a malformed platform album).
        return True
    if any(item.album_group for item in group):
        # Two-or-more occurrences from one album: an album pack is the
        # natural unit.  Count the whole group, not just this run's budget, so
        # ``--limit=1`` on a 10-track album does not downgrade it to a track.
        return len(group) >= 2
    return False
