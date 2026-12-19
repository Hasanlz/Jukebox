"""Runner tests with fake indexer/selector/client/importer and an in-memory queue.

The fakes implement the same protocols ticket 10/12 define; no network or real
filesystem is touched.
"""

from __future__ import annotations

import hashlib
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
    IndexerError,
    RankedRelease,
    Selection,
    TorrentComplete,
    TorrentFailure,
    TorrentFailureReason,
    TorrentHandle,
    choose,
    parse_release,
    plan,
)
from jukebox.torrent._qbittorrent import TorrentSource


# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------


def track(
    track_id: str,
    *,
    title: str = "Song",
    album: str | None = "Album",
    artist: str = "Artist",
    album_artist: str | None = "Artist",
    number: int = 1,
    year: int | None = 2020,
) -> Track:
    return Track(
        id=track_id,
        title=title,
        artist=artist,
        album=album,
        track_number=number,
        duration_seconds=180,
        album_artist=album_artist,
        platform="qobuz",
        native_id=track_id,
        year=year,
        disc_number=1,
    )


def album_occurrences(album: str = "Album", count: int = 10, *, album_id: str = "a1"):
    return [
        WantedOccurrence.album_track(
            track(
                f"{album_id}-t{number}",
                title=f"Track {number}",
                album=album,
                number=number,
            ),
            album_native_id=album_id,
            album_title=album,
        )
        for number in range(1, count + 1)
    ]


def album_release(
    album: str = "Album",
    *,
    artist: str = "Artist",
    year: int = 2020,
    tracks: int = 10,
    size: int = 1_000_000,
    seed: str = "a",
) -> Release:
    title = f"{artist} - {album} ({year}) [FLAC 16/44.1] {tracks} tracks"
    parsed = parse_release(title).as_dict()
    info_hash = hashlib.sha1(f"{album}|{seed}".encode()).hexdigest()
    return Release(
        title=title,
        indexer="Prowlarr",
        info_hash=info_hash,
        magnet_url=f"magnet:?xt=urn:btih:{info_hash}",
        size=size,
        seeders=20,
        quality=Quality(parsed["quality"]),
        parsed=parsed,
    )


def track_release(title: str = "Song", *, seed: str = "a") -> Release:
    raw = f"Artist - {title} [MP3 128]"
    parsed = parse_release(raw).as_dict()
    info_hash = hashlib.sha1(f"{title}|{seed}".encode()).hexdigest()
    return Release(
        title=raw,
        indexer="Prowlarr",
        info_hash=info_hash,
        magnet_url=f"magnet:?xt=urn:btih:{info_hash}",
        size=10_000,
        seeders=5,
        quality=Quality(parsed["quality"]),
        parsed=parsed,
    )


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeIndexer:
    def __init__(self, results=None, *, default=None, error=None):
        self.results = results or {}
        self.default = list(default or [])
        self.error = error
        self.calls: list[str] = []

    def search(self, query):
        self.calls.append(query)
        if self.error is not None:
            raise self.error
        for fragment, releases in self.results.items():
            if fragment.casefold() in query.casefold():
                return list(releases)
        return list(self.default)


class FakeStatus:
    def __init__(self, progress: float = 0.0, state: str = "downloading"):
        self.progress = progress
        self.download_speed = 1_234_567
        self.state = state


class FakeClient:
    def __init__(self, *, wait_results=None):
        self.added: list[tuple[TorrentSource, str | None]] = []
        self.waits = 0
        self.removed: list[tuple[str, bool]] = []
        self.statuses: dict[str, FakeStatus] = {}
        self.names: dict[str, str] = {}
        self.wait_results = list(wait_results or [])

    def attach(self, info_hash: str, *, progress: float = 0.5) -> None:
        self.statuses[info_hash] = FakeStatus(progress)

    def add(self, source, *, save_path=None, **kwargs):
        self.added.append((source, save_path))
        info_hash = getattr(source, "info_hash", None) or hashlib.sha1(
            repr(source).encode()
        ).hexdigest()
        name = getattr(source, "name", None) or "Album"
        self.statuses[info_hash] = FakeStatus(0.0)
        self.names[info_hash] = name
        return TorrentHandle(info_hash=info_hash, name=name, save_path=Path(save_path))

    def status(self, info_hash):
        return self.statuses.get(info_hash)

    def wait(self, info_hash):
        self.waits += 1
        if self.wait_results:
            result = self.wait_results.pop(0)
        else:
            result = None
        if isinstance(result, Exception):
            raise result
        if result is not None:
            if isinstance(result, TorrentComplete):
                self.statuses[info_hash] = FakeStatus(1.0, "complete")
            return result
        self.statuses[info_hash] = FakeStatus(1.0, "complete")
        return TorrentComplete(
            info_hash=info_hash,
            content_path=Path("/downloads/content"),
            save_path=Path("/downloads"),
            name=self.names.get(info_hash, "Album"),
        )

    def remove(self, info_hash, *, delete_files=False):
        self.removed.append((info_hash, delete_files))
        self.statuses.pop(info_hash, None)


class CrashAfterAdd(BaseException):
    """Simulate a process crash immediately after the torrent is added."""


class CrashingClient(FakeClient):
    def wait(self, info_hash):
        raise CrashAfterAdd("simulated crash after add")


class ReleaseAwareClient(FakeClient):
    """Fail waits for one dead hash and complete every other release."""

    def __init__(self, bad_hash):
        super().__init__()
        self.bad_hash = bad_hash

    def wait(self, info_hash):
        self.waits += 1
        if info_hash == self.bad_hash:
            return TorrentFailure(
                info_hash=info_hash,
                reason=TorrentFailureReason.STALLED,
                message="torrent made no progress for 300 seconds",
            )
        self.statuses[info_hash] = FakeStatus(1.0, "complete")
        return TorrentComplete(
            info_hash=info_hash,
            content_path=Path("/downloads/content"),
            save_path=Path("/downloads"),
            name=self.names.get(info_hash, "Album"),
        )


class FakeImporter:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []

    def import_torrent(self, complete, occurrences, *, quality, allow_better=False):
        self.calls.append((complete, list(occurrences), quality, allow_better))
        if self.results:
            result = self.results.pop(0)
        else:
            result = None
        if callable(result):
            result = result(occurrences)
        return result


def import_all(occurrences, *, quality=Quality.CD):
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


class FakeSelector:
    def __init__(self, *releases):
        self.releases = list(releases)
        self.calls = 0

    def choose(self, candidates, acquisition, quality, **kwargs):
        self.calls += 1
        return Selection(
            selected=tuple(RankedRelease(release, 1.0) for release in self.releases)
        )


def make_queue(occurrences):
    queue = InMemoryQueue()
    queue.add_occurrences(occurrences)
    return queue


def runner(
    *,
    indexer,
    client,
    importer,
    queue,
    selector=choose,
    progress=None,
    **kwargs,
):
    kwargs.setdefault("download_root", Path("/downloads"))
    kwargs.setdefault("free_space", 10**12)
    return AcquisitionRunner(
        indexer,
        selector,
        client,
        importer,
        queue,
        progress,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Acceptance cases
# ---------------------------------------------------------------------------


def test_redacted_torrent_url_is_reauthenticated_before_adding():
    """Prowlarr download URLs need the indexer key qBittorrent cannot know.

    Releases are persisted with ``apikey=[redacted]``; the runner must put the
    key back on the URL it hands to the torrent client, otherwise the .torrent
    fetch is answered with HTTP 401.
    """

    secret = "deadbeefcafe"
    occurrences = album_occurrences(count=10)
    queue = make_queue(occurrences)
    release = replace(
        album_release(tracks=10),
        magnet_url=None,
        torrent_url=(
            "http://prowlarr:9696/1/download?apikey=[redacted]&link=abc"
        ),
    )

    class RedactingIndexer(FakeIndexer):
        def authenticated_url(self, url):
            return None if url is None else url.replace("[redacted]", secret)

    client = FakeClient()
    runner(
        indexer=RedactingIndexer(default=[release]),
        client=client,
        importer=FakeImporter([import_all(occurrences)]),
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert len(client.added) == 1
    source = client.added[0][0]
    assert secret in str(source.value)
    assert "[redacted]" not in str(source.value)


def test_one_album_pack_satisfies_ten_tracks_and_is_downloaded_once():
    occurrences = album_occurrences(count=10)
    queue = make_queue(occurrences)
    release = album_release(tracks=10)
    indexer = FakeIndexer(default=[release])
    client = FakeClient()
    importer = FakeImporter([import_all(occurrences)])

    report = runner(
        indexer=indexer,
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert len(client.added) == 1
    assert len(importer.calls) == 1
    assert len(report.plans) == 1
    assert report.complete_count == 10
    assert all(row.status is State.COMPLETE for row in queue.occurrences())
    assert len(queue.torrents()) >= 1
    # Default cleanup removes torrent + data after import.
    assert client.removed and client.removed[0][1] is True


def test_sqlite_refresh_keeps_alternate_album_packs(tmp_path):
    # Alternate albums live in the occurrence's track JSON, not in the
    # acquisitions table. Re-reading the row after a refresh must not drop
    # them, or the run silently searches only the primary album.
    from jukebox.queue import SqliteQueue

    wanted_track = replace(
        track("t1", title="New Divide", album="Transformers"),
        alternate_albums=("Papercuts",),
    )
    occurrence = WantedOccurrence.direct(wanted_track)
    queue = SqliteQueue(tmp_path / "queue.sqlite3")
    queue.add_occurrences([occurrence])
    plans = plan(queue.occurrences())
    instance = runner(
        indexer=FakeIndexer(),
        client=FakeClient(),
        importer=FakeImporter(),
        queue=queue,
    )

    acquisition = instance._ensure_rows(plans[0])

    assert acquisition.alternate_albums == ("Papercuts",)


def test_two_playlists_share_one_album_download():
    first = WantedOccurrence.playlist_entry(
        track("t1", title="One", number=1),
        playlist_native_id="p1",
        ordinal=1,
        playlist_title="First list",
    )
    second = WantedOccurrence.playlist_entry(
        track("t2", title="Two", number=2),
        playlist_native_id="p2",
        ordinal=1,
        playlist_title="Second list",
    )
    queue = make_queue([first, second])
    release = album_release(tracks=2)
    client = FakeClient()
    importer = FakeImporter([import_all([first, second])])

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert len(client.added) == 1
    assert report.complete_count == 2
    assert {row.status for row in queue.occurrences()} == {State.COMPLETE}


def test_partial_pack_leaves_missing_pending_and_tries_next_candidate():
    occurrences = album_occurrences(count=10)
    queue = make_queue(occurrences)
    first = album_release(tracks=10, seed="a")
    second = album_release(tracks=10, seed="b", size=2_000_000)
    indexer = FakeIndexer(default=[first, second])
    client = FakeClient()

    def first_import(wanted):
        return ImportResult(
            imported=tuple(
                ImportedTrack(item.key, f"/music/{item.track.title}.flac")
                for item in wanted[:7]
            ),
            missing=tuple(item.key for item in wanted[7:]),
            reason="import failed: tracks missing from release",
        )

    importer = FakeImporter([first_import, lambda wanted: import_all(wanted)])

    report = runner(
        indexer=indexer,
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert len(client.added) == 2
    assert len(importer.calls) == 2
    assert len(importer.calls[0][1]) == 10
    assert len(importer.calls[1][1]) == 3
    assert report.complete_count == 10
    assert all(row.status is State.COMPLETE for row in queue.occurrences())


def test_single_track_with_album_falls_back_to_an_album_pack():
    occurrence = WantedOccurrence.direct(
        track("t1", title="Track 1", album="Album", number=1)
    )
    queue = make_queue([occurrence])
    release = album_release(tracks=10)
    client = FakeClient()
    importer = FakeImporter([import_all([occurrence])])

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert len(client.added) == 1
    assert report.complete_count == 1
    assert queue.occurrence(occurrence.key).status is State.COMPLETE


def test_ticket12_style_importer_signature_is_supported():
    occurrences = album_occurrences(count=1)
    queue = make_queue(occurrences)
    release = album_release(tracks=1)
    calls = []

    class PathImporter:
        def import_torrent(
            self, content_path, files, occurrences, quality, options
        ):
            calls.append((content_path, files, occurrences, quality, options))
            return import_all(occurrences)

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=FakeClient(),
        importer=PathImporter(),
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert report.complete_count == 1
    content_path, files, wanted, quality, options = calls[0]
    assert str(content_path) == "/downloads/content"
    assert files == ()
    assert list(wanted) == list(occurrences)
    assert quality is Quality.CD
    assert options == {}


def test_importer_internal_typeerror_is_reported_without_reinvoking():
    occurrences = album_occurrences(count=1)
    queue = make_queue(occurrences)
    release = album_release(tracks=1)

    class BrokenImporter:
        def __init__(self):
            self.calls = 0

        def import_torrent(
            self, complete, occurrences, *, quality, allow_better=False
        ):
            self.calls += 1
            raise TypeError("broken inside importer")

    importer = BrokenImporter()

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=FakeClient(),
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert importer.calls == 1
    row = queue.occurrence(occurrences[0].key)
    assert row.status is State.FAILED
    assert "broken inside importer" in (row.reason or "")
    assert "positional arguments" not in (row.reason or "")
    assert report.failed_count == 1


def test_positional_path_importer_signature_is_still_supported():
    occurrences = album_occurrences(count=1)
    queue = make_queue(occurrences)
    release = album_release(tracks=1)
    calls = []

    class LegacyImporter:
        def import_torrent(self, first, second, third):
            calls.append((first, second, third))
            return import_all(third)

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=FakeClient(),
        importer=LegacyImporter(),
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert report.complete_count == 1
    content_path, files, wanted = calls[0]
    assert str(content_path) == "/downloads/content"
    assert files == ()
    assert list(wanted) == list(occurrences)


def test_a_failed_release_is_retried_from_the_torrent_cache():
    occurrences = album_occurrences(count=2)
    queue = make_queue(occurrences)
    release = album_release(tracks=2)
    client = FakeClient(
        wait_results=[
            TorrentFailure(
                info_hash=release.info_hash,
                reason=TorrentFailureReason.STALLED,
                message="tracker connection reset",
            )
        ]
    )
    importer = FakeImporter([import_all(occurrences)])

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert len(client.added) == 2
    # The dead magnet is dropped and the same hash is retried from a public
    # .torrent cache, which supplies trackers qBittorrent could not reach.
    assert (release.info_hash, True) in client.removed
    assert client.added[1][0].value == (
        f"https://itorrents.net/torrent/{release.info_hash}.torrent"
    )
    assert client.waits == 2
    assert report.complete_count == 2
    assert all(row.status is State.COMPLETE for row in queue.occurrences())


@pytest.mark.parametrize(
    "failure_reason",
    [
        TorrentFailureReason.TIMEOUT,
        TorrentFailureReason.ERROR,
        TorrentFailureReason.MISSING_FILES,
    ],
)
def test_non_stalled_wait_failure_does_not_wait_on_the_same_handle_again(
    failure_reason,
):
    occurrences = album_occurrences(count=1)
    queue = make_queue(occurrences)
    release = album_release(tracks=1)
    client = FakeClient(
        wait_results=[
            TorrentFailure(
                info_hash=release.info_hash,
                reason=failure_reason,
                message=failure_reason.value,
            )
        ]
    )

    runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=FakeImporter(),
        queue=queue,
        quality=Quality.CD,
        max_attempts=2,
    ).run()

    assert len(client.added) == 1
    assert client.waits == 1
    row = queue.occurrence(occurrences[0].key)
    assert failure_reason.value in (row.reason or "")


def test_lossy_only_reason_surfaces_on_unmatched_occurrence():
    occurrence = WantedOccurrence.direct(track("t1", title="Song"))
    queue = make_queue([occurrence])
    release = track_release("Song")
    client = FakeClient()

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=FakeImporter(),
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert client.added == []
    row = queue.occurrence(occurrence.key)
    assert row.status is State.UNMATCHED
    assert row.reason == "only lossy (needs --allow-lossy)"
    assert report.unmatched_count == 1
    candidates = queue.candidates(occurrence.acquisition_id)
    assert any(
        candidate.reason == "only lossy (needs --allow-lossy)"
        for candidate in candidates
    )


def test_above_ceiling_reason_surfaces_on_unmatched_occurrence():
    occurrence = WantedOccurrence.direct(track("t1"))
    queue = make_queue([occurrence])
    release = album_release(tracks=10)
    release = replace(
        release,
        quality=Quality.HIRES_96,
        title="Artist - Album (2020) [FLAC 24/96] 10 tracks",
        parsed=parse_release("Artist - Album (2020) [FLAC 24/96] 10 tracks").as_dict(),
    )
    client = FakeClient()

    runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=FakeImporter(),
        queue=queue,
        quality=Quality.CD,
    ).run()

    row = queue.occurrence(occurrence.key)
    assert client.added == []
    assert row.status is State.UNMATCHED
    assert row.reason == "only above quality ceiling (needs --allow-better)"


def test_resume_reattaches_by_hash_instead_of_searching_or_adding():
    occurrence = WantedOccurrence.album_track(
        track("t1", title="Track 1"),
        album_native_id="a1",
        album_title="Album",
    )
    queue = make_queue([occurrence])
    release = album_release(tracks=1)
    # Produce the crash state through the production path: the runner adds
    # the torrent, persists its hash and selection, then dies in wait().
    with pytest.raises(CrashAfterAdd):
        runner(
            indexer=FakeIndexer(default=[release]),
            client=CrashingClient(),
            importer=FakeImporter(),
            queue=queue,
            quality=Quality.CD,
        ).run()
    assert queue.acquisition(occurrence.acquisition_id).selected == release
    assert queue.torrent(release.info_hash) is not None

    client = FakeClient()
    client.attach(release.info_hash, progress=0.4)
    importer = FakeImporter([import_all([occurrence])])
    indexer = FakeIndexer(error=AssertionError("search must not run on resume"))

    report = runner(
        indexer=indexer,
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert indexer.calls == []
    assert client.added == []
    assert client.waits == 1
    assert report.complete_count == 1
    assert queue.occurrence(occurrence.key).status is State.COMPLETE


def test_failed_resumed_torrent_is_removed_and_replaced():
    """A dead persisted hash must not be reattached forever.

    The first cycle crashes after add so selection and the persisted torrent
    come from production code; the resumed run rejects the stalled hash,
    records the failure against the release and skips it even though the
    indexer still returns it ahead of the fresh release.
    """

    occurrence = WantedOccurrence.album_track(
        track("t1", title="Track 1"),
        album_native_id="a1",
        album_title="Album",
    )
    queue = make_queue([occurrence])
    stale = album_release(tracks=1, seed="stale")
    fresh = album_release(tracks=1, seed="fresh")
    with pytest.raises(CrashAfterAdd):
        runner(
            indexer=FakeIndexer(default=[stale, fresh]),
            selector=FakeSelector(stale, fresh),
            client=CrashingClient(),
            importer=FakeImporter(),
            queue=queue,
            quality=Quality.CD,
        ).run()

    client = ReleaseAwareClient(stale.info_hash)
    client.attach(stale.info_hash, progress=0.3)
    importer = FakeImporter([import_all([occurrence])])

    report = runner(
        indexer=FakeIndexer(default=[stale, fresh]),
        selector=FakeSelector(stale, fresh),
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
        max_attempts=2,
    ).run()

    assert (stale.info_hash, True) in client.removed
    assert [source.info_hash for source, _ in client.added] == [fresh.info_hash]
    assert report.complete_count == 1
    assert queue.occurrence(occurrence.key).status is State.COMPLETE
    stale_candidate = next(
        candidate
        for candidate in queue.candidates(occurrence.acquisition_id)
        if candidate.release.info_hash == stale.info_hash
    )
    assert stale_candidate.reason and not stale_candidate.selected
    assert stale_candidate.attempts >= 2


def test_prioritize_files_keeps_same_titled_tracks_on_different_numbers():
    # Two tracks called "Intro" on tracks 1 and 2 are distinct wanted tracks;
    # deduplicating by (title, artist) marked the second file priority 0.
    occurrences = [
        WantedOccurrence.direct(track("t1", title="Intro", number=1)),
        WantedOccurrence.direct(track("t2", title="Intro", number=2)),
    ]
    queue = make_queue(occurrences)
    files = [Path("01 - Intro.flac"), Path("02 - Intro.flac")]

    class FileClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.priorities = None

        def files(self, info_hash):
            return files

        def set_file_priorities(self, info_hash, priorities):
            self.priorities = priorities

    client = FileClient()
    instance = runner(
        indexer=FakeIndexer(),
        client=client,
        importer=FakeImporter(),
        queue=queue,
        quality=Quality.CD,
    )

    instance._prioritize_files("abc123", occurrences)

    assert client.priorities == {0: 1, 1: 1}


def test_limit_downloads_only_the_budget_and_leaves_the_rest_pending():
    occurrences = [
        WantedOccurrence.direct(track(f"t{index}", title=f"Song {index}", album=f"Album {index}"))
        for index in range(1, 4)
    ]
    queue = make_queue(occurrences)
    universal = album_release(tracks=1)
    client = FakeClient()
    importer = FakeImporter([import_all([occurrence]) for occurrence in occurrences])

    report = runner(
        indexer=FakeIndexer(default=[universal]),
        selector=FakeSelector(universal),
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run(limit=1)

    assert len(report.plans) == 1
    assert len(client.added) == 1
    assert queue.occurrence(occurrences[0].key).status is State.COMPLETE
    assert queue.occurrence(occurrences[1].key).status is State.PENDING
    assert queue.occurrence(occurrences[2].key).status is State.PENDING


def test_five_consecutive_hard_failures_stop_with_queue_intact():
    occurrences = [
        WantedOccurrence.direct(
            track(f"t{index}", title=f"Song {index}", album=None, album_artist=None)
        )
        for index in range(1, 7)
    ]
    queue = make_queue(occurrences)
    client = FakeClient()
    indexer = FakeIndexer(error=IndexerError("indexer unreachable", retryable=True))

    report = runner(
        indexer=indexer,
        client=client,
        importer=FakeImporter(),
        queue=queue,
        quality=Quality.CD,
    ).run()

    assert report.stopped is True
    assert "5 consecutive" in (report.reason or "")
    states = [queue.occurrence(item.key).status for item in occurrences]
    assert states[:5] == [State.FAILED] * 5
    assert states[5] is State.PENDING
    assert client.added == []


def test_free_space_preflight_rejects_oversized_release_without_adding():
    occurrences = album_occurrences(count=2)
    queue = make_queue(occurrences)
    release = album_release(tracks=2, size=10**12)
    client = FakeClient()

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=FakeImporter(),
        queue=queue,
        quality=Quality.CD,
        free_space=100,
    ).run()

    assert client.added == []
    row = queue.occurrence(occurrences[0].key)
    assert row.status is State.FAILED
    assert "free disk space" in (row.reason or "")
    assert report.failed_count == 2
    assert any(
        "free disk space" in (candidate.reason or "")
        for candidate in queue.candidates(occurrences[0].acquisition_id)
    )


def test_progress_events_cover_the_whole_lifecycle():
    occurrences = album_occurrences(count=2)
    queue = make_queue(occurrences)
    release = album_release(tracks=2)
    events = []

    runner(
        indexer=FakeIndexer(default=[release]),
        client=FakeClient(),
        importer=FakeImporter([import_all(occurrences)]),
        queue=queue,
        quality=Quality.CD,
        progress=events.append,
    ).run()

    kinds = [event.kind for event in events]
    assert "searching" in kinds
    assert "selected" in kinds
    assert "downloading" in kinds
    assert "importing" in kinds
    assert "done" in kinds

    downloading = next(event for event in events if event.kind == "downloading")
    assert downloading.progress is not None
    assert downloading.speed is not None
    assert downloading.release is release
    assert downloading.acquisition is not None

    done = [event for event in events if event.kind == "done"]
    assert len(done) == 2
    assert all(event.path and event.quality is Quality.CD for event in done)
    assert all(event.indexer == "Prowlarr" for event in done)


def test_keep_torrents_leaves_it_seeding():
    occurrences = album_occurrences(count=1)
    queue = make_queue(occurrences)
    release = album_release(tracks=1)
    client = FakeClient()

    runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=FakeImporter([import_all(occurrences)]),
        queue=queue,
        quality=Quality.CD,
        keep_torrents=True,
    ).run()

    assert client.removed == []
    record = queue.torrents(occurrences[0].acquisition_id)[0]
    assert record.state == "seeding"


def test_cached_search_does_not_hit_the_indexer_twice_for_the_same_query():
    first = WantedOccurrence.direct(
        track("t1", title="Song", album=None, album_artist=None)
    )
    second = WantedOccurrence.direct(
        track("t2", title="Song", album=None, album_artist=None)
    )
    queue = make_queue([first, second])
    release = track_release("Song")
    indexer = FakeIndexer(default=[release])
    client = FakeClient()

    runner(
        indexer=indexer,
        client=client,
        importer=FakeImporter([import_all([first]), import_all([second])]),
        queue=queue,
        quality=Quality.CD,
        allow_lossy=True,
    ).run()

    # Both acquisitions have identical cleaned queries; the second is served
    # from CandidateCache.
    assert len(indexer.calls) == len(set(indexer.calls))
    assert len(client.added) == 2


def test_planner_accepts_ready_made_plans_without_exploding():
    occurrences = album_occurrences(count=2)
    queue = make_queue(occurrences)
    prepared = plan(occurrences)
    release = album_release(tracks=2)

    report = runner(
        indexer=FakeIndexer(default=[release]),
        client=FakeClient(),
        importer=FakeImporter([import_all(occurrences)]),
        queue=queue,
        quality=Quality.CD,
    ).run(prepared)

    assert report.planned == 1
    assert report.complete_count == 2


def test_import_failure_is_recorded_on_candidate_and_exhausted_across_runs():
    occurrence = WantedOccurrence.direct(track("t1", title="Song"))
    queue = make_queue([occurrence])
    release = album_release(tracks=10)
    importer = FakeImporter(
        [
            lambda wanted: ImportResult(
                missing=tuple(item.key for item in wanted)
            )
            for _ in range(3)
        ]
    )
    client = FakeClient()

    instance = runner(
        indexer=FakeIndexer(default=[release]),
        client=client,
        importer=importer,
        queue=queue,
        quality=Quality.CD,
        max_attempts=2,
    )

    instance.run()
    candidate = queue.candidates(occurrence.acquisition_id)[0]
    assert candidate.selected is False
    assert candidate.reason and "missing" in candidate.reason
    assert candidate.attempts == 1

    instance.run()
    candidate = queue.candidates(occurrence.acquisition_id)[0]
    assert candidate.selected is False
    assert candidate.reason and "missing" in candidate.reason
    assert candidate.attempts == 2
    assert len(client.added) == 2
    assert client.waits == 2

    instance.run()
    assert len(client.added) == 2
    assert client.waits == 2
    assert len(importer.calls) == 2


def test_missing_tracks_without_another_candidate_end_unmatched():
    occurrence = WantedOccurrence.direct(track("t1", title="Song"))
    queue = make_queue([occurrence])
    release = album_release(tracks=10)
    importer = FakeImporter([ImportResult(missing=(occurrence.key,))])

    runner(
        indexer=FakeIndexer(default=[release]),
        client=FakeClient(),
        importer=importer,
        queue=queue,
        quality=Quality.CD,
    ).run()

    row = queue.occurrence(occurrence.key)
    assert row.status is State.UNMATCHED
    assert row.reason and "missing" in row.reason


def test_source_normalizes_or_falls_back_from_malformed_release_hashes():
    valid = hashlib.sha1(b"valid").hexdigest()
    occurrence = WantedOccurrence.direct(track("t1", title="Song"))
    instance = runner(
        indexer=FakeIndexer(default=[]),
        client=FakeClient(),
        importer=FakeImporter([]),
        queue=make_queue([occurrence]),
    )
    with_magnet = replace(
        album_release(tracks=10),
        info_hash="not-a-hash",
        magnet_url=f"magnet:?xt=urn:btih:{valid}",
    )
    source = instance._source(with_magnet)
    assert source is not None
    assert source.info_hash == valid

    without_source = replace(
        album_release(tracks=10),
        info_hash="not-a-hash",
        magnet_url=None,
        torrent_url=None,
    )
    assert instance._source(without_source) is None
