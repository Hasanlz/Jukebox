"""Concurrency contract for :class:`AcquisitionRunner`.

These tests keep the parallelism honest: real overlap (a barrier, not sleeps),
plan-ordered reports, a breaker that stops submitting, a disk-space budget that
parallel preflights cannot overcommit, and a queue that survives worker
threads.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from jukebox.domain import Quality, Release, Track
from jukebox.queue import InMemoryQueue
from jukebox.queue._model import State, WantedOccurrence
from jukebox.torrent import (
    AcquisitionRunner,
    ImportedTrack,
    ImportResult,
    RankedRelease,
    Selection,
    TorrentComplete,
    TorrentFailure,
    TorrentHandle,
    parse_release,
)

# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------


def track(track_id: str, *, title: str = "Song", album: str = "album1") -> Track:
    return Track(
        id=track_id,
        title=title,
        artist="Artist",
        album=album,
        track_number=1,
        duration_seconds=180,
        album_artist="Artist",
        platform="qobuz",
        native_id=track_id,
        year=2020,
        disc_number=1,
    )


def occurrences(albums: list[str]) -> list[WantedOccurrence]:
    result: list[WantedOccurrence] = []
    for album in albums:
        result.append(
            WantedOccurrence.album_track(
                track(f"{album}-t1", title=f"{album} Track", album=album),
                album_native_id=album,
                album_title=album,
            )
        )
    return result


def release_for(album: str) -> Release:
    title = f"Artist - {album} (2020) [FLAC 16/44.1] 1 tracks"
    parsed = parse_release(title).as_dict()
    info_hash = hashlib.sha1(album.encode()).hexdigest()
    return Release(
        title=title,
        indexer="Prowlarr",
        info_hash=info_hash,
        magnet_url=f"magnet:?xt=urn:btih:{info_hash}",
        size=1000,
        seeders=20,
        quality=Quality(parsed["quality"]),
        parsed=parsed,
    )


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeIndexer:
    def __init__(self, albums: list[str]) -> None:
        self._releases = [release_for(album) for album in albums]

    def search(self, query: str) -> list[Release]:
        return list(self._releases)


class MatchingSelector:
    """Pick the release whose exact title starts with the acquisition album."""

    def __init__(self, albums: list[str]) -> None:
        self._by_album = {album: release_for(album) for album in albums}

    def choose(self, candidates, acquisition, quality, **kwargs):
        match = self._by_album.get(acquisition.album or "")
        if match is None:
            return Selection(reason="no match")
        return Selection(selected=(RankedRelease(match, 1.0),))


class ImportAll:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self._lock = threading.Lock()

    def import_torrent(self, complete, occurrences, *, quality, allow_better=False):
        with self._lock:
            self.calls.append((complete.info_hash, len(occurrences)))
        return ImportResult(
            imported=tuple(
                ImportedTrack(
                    occurrence.key,
                    f"/music/{occurrence.track.title}.flac",
                    quality,
                )
                for occurrence in occurrences
            )
        )


class BarrierClient:
    """Hold ``wait`` until ``expected`` workers are inside it.

    The gate is the proof of overlap: a runner that only allows fewer workers
    times the test out instead of passing on a lucky scheduling order.  Once
    the gate opens it stays open, so later batches do not have to align.
    """

    def __init__(self, expected: int, *, slow: set[str] | None = None) -> None:
        self._expected = expected
        self._gate = threading.Event()
        self._slow = set(slow or ())
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.added: list[str] = []
        self.removed: list[str] = []

    def add(self, source, *, save_path=None, **kwargs) -> TorrentHandle:
        info_hash = source.info_hash
        with self._lock:
            self.added.append(info_hash)
        return TorrentHandle(
            info_hash=info_hash, name="Album", save_path=Path(save_path)
        )

    def status(self, info_hash: str):
        return None

    def wait(self, info_hash: str):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            if self.active >= self._expected:
                self._gate.set()
        if not self._gate.wait(timeout=5):
            raise TimeoutError("not enough acquisitions overlapped")
        if info_hash in self._slow:
            time.sleep(0.05)
        with self._lock:
            self.active -= 1
        return TorrentComplete(
            info_hash=info_hash,
            content_path=Path("/downloads/content"),
            save_path=Path("/downloads"),
            name="Album",
        )

    def remove(self, info_hash: str, *, delete_files: bool = False) -> None:
        with self._lock:
            self.removed.append(info_hash)


class FailingClient(BarrierClient):
    def __init__(self) -> None:
        super().__init__(1)

    def wait(self, info_hash: str):
        return TorrentFailure(
            info_hash=info_hash,
            reason="error",
            message="tracker rejected the torrent",
        )


def make_runner(
    *,
    albums: list[str],
    client,
    queue=None,
    importer=None,
    progress=None,
    free_space=10**12,
    max_parallel: int = 1,
    max_attempts: int = 2,
) -> tuple[AcquisitionRunner, InMemoryQueue]:
    if queue is None:
        queue = InMemoryQueue()
    if isinstance(queue, InMemoryQueue) and not queue.occurrences():
        queue.add_occurrences(occurrences(albums))
    return (
        AcquisitionRunner(
            FakeIndexer(albums),
            MatchingSelector(albums),
            client,
            importer or ImportAll(),
            queue,
            progress,
            quality=Quality.CD,
            download_root=Path("/downloads"),
            free_space=free_space,
            max_parallel=max_parallel,
            max_attempts=max_attempts,
        ),
        queue,
    )


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


def test_max_parallel_overlaps_acquisitions():
    albums = [f"album{index}" for index in range(1, 7)]
    client = BarrierClient(3)
    runner, queue = make_runner(
        albums=albums, client=client, max_parallel=3
    )

    report = runner.run()

    assert client.peak == 3
    assert len(client.added) == 6
    assert report.complete_count == 6
    assert report.failed_count == 0
    assert all(row.status is State.COMPLETE for row in queue.occurrences())


def test_max_parallel_one_stays_serial():
    albums = [f"album{index}" for index in range(1, 5)]
    client = BarrierClient(1)
    runner, _ = make_runner(albums=albums, client=client, max_parallel=1)

    report = runner.run()

    assert client.peak == 1
    assert report.complete_count == 4


def test_report_keys_follow_plan_order():
    albums = [f"album{index}" for index in range(1, 7)]
    # The first plan finishes last: completion order must not leak into the
    # report.
    slow = {release_for(albums[0]).info_hash}
    client = BarrierClient(3, slow=slow)
    runner, queue = make_runner(
        albums=albums, client=client, max_parallel=3
    )

    report = runner.run()

    expected = [occurrence.key for occurrence in queue.occurrences()]
    assert list(report.completed) == expected


def test_breaker_stops_submitting_new_plans():
    albums = [f"album{index}" for index in range(1, 13)]
    client = FailingClient()
    runner, _ = make_runner(
        albums=albums,
        client=client,
        max_parallel=2,
        max_attempts=1,
    )

    report = runner.run()

    assert report.stopped is True
    assert "consecutive hard failures" in (report.reason or "")
    assert len(client.added) < 12
    assert report.failed_count >= 5


# ---------------------------------------------------------------------------
# Space budget
# ---------------------------------------------------------------------------


def test_parallel_preflight_reserves_free_space():
    albums = ["album1"]
    runner, _ = make_runner(
        albums=albums,
        client=BarrierClient(1),
        free_space=150,
        max_parallel=1,
    )
    release = replace(release_for("album1"), size=100)

    reason, first = runner._reserve_space(release)
    assert reason is None
    assert first == 100

    reason, second = runner._reserve_space(release)
    assert second == 0
    assert reason is not None and "free disk space" in reason

    runner._release_space(first)
    reason, third = runner._reserve_space(release)
    assert reason is None
    assert third == 100


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_max_parallel_is_bounded():
    with pytest.raises(ValueError, match="at most"):
        make_runner(
            albums=["album1"],
            client=BarrierClient(1),
            max_parallel=99,
        )
