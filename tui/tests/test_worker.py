"""Worker/control-seam tests with fakes; no network or real torrent client."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

from jukebox.domain import Release, Track
from jukebox.queue import SqliteQueue
from jukebox.queue._model import Acquisition, Candidate, State, WantedOccurrence
from jukebox.torrent import (
    ImportOptions,
    ImportResult,
    ImportedTrack,
    TorrentComplete,
    TorrentFile,
    TorrentHandle,
    TorrentState,
    TorrentStatus,
)

from quaver.worker import (
    AcquisitionWorker,
    ControlledClient,
    ControlledImporter,
    RunControls,
    WorkerServices,
    retry_occurrences,
)

TRACK = Track(
    id="1",
    title="Song",
    artist="Artist",
    album="Album",
    track_number=1,
    platform="deezer",
    native_id="1",
)


def occurrence() -> WantedOccurrence:
    return WantedOccurrence.direct(TRACK)


class Client:
    def __init__(self) -> None:
        self.pauses: list[str] = []
        self.resumes: list[str] = []
        self.files_called = 0

    def add(self, source, **kwargs) -> TorrentHandle:
        return TorrentHandle(info_hash="a" * 40, name="release")

    def status(self, info_hash: str) -> TorrentStatus:
        return TorrentStatus(
            info_hash=info_hash,
            name="release",
            state=TorrentState.COMPLETE,
            raw_state="uploading",
            progress=1.0,
            bytes_done=1024,
            bytes_total=1024,
            download_speed=0,
            eta_seconds=0,
            seeds=3,
            leechers=0,
            peers=1,
            swarm_seeds=3,
            swarm_leechers=0,
            save_path=Path("/tmp"),
            content_path=Path("/tmp/release"),
        )

    def files(self, info_hash: str) -> list[TorrentFile]:
        self.files_called += 1
        return [TorrentFile(name="one.flac", size=1024, progress=1.0)]

    def remove(self, info_hash: str, *, delete_files: bool = False) -> None:
        pass

    def pause(self, info_hash: str) -> None:
        self.pauses.append(info_hash)

    def resume(self, info_hash: str) -> None:
        self.resumes.append(info_hash)


class Indexer:
    def search(self, query: str, *args, **kwargs) -> list[Release]:
        return [
            Release(
                title="Artist - Song [FLAC 16-44]",
                indexer="Indexer",
                info_hash="a" * 40,
                magnet_url="magnet:?xt=urn:btih:" + "a" * 40,
                size=1024,
                seeders=3,
            )
        ]

    def close(self) -> None:
        pass


class Importer:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.seen: list[str] = []

    def import_torrent(self, complete, occurrences, **kwargs) -> ImportResult:
        self.seen.extend(item.key for item in occurrences)
        imported = []
        for item in occurrences:
            path = self.root / f"{item.key}.flac"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fLaC")
            imported.append(ImportedTrack(item.key, path))
        return ImportResult(imported=tuple(imported))


class DummyApp:
    def __init__(self) -> None:
        self.events: list = []

    def post_message(self, message) -> None:
        self.events.append(message.event)


def test_controlled_client_defaults_to_configured_stall_timeout():
    """The runner calls wait() bare; a stall still has to trip the setting."""

    class StalledClient:
        _config = type(
            "Config",
            (),
            {"stall_timeout": 30.0, "completion_timeout": 3600.0},
        )()

        def status(self, info_hash: str) -> TorrentStatus:
            return TorrentStatus(
                info_hash=info_hash,
                name="release",
                state=TorrentState.DOWNLOADING,
                raw_state="downloading",
                progress=0.0,
                bytes_done=0,
                bytes_total=1024,
                download_speed=0,
                eta_seconds=0,
                seeds=1,
                leechers=0,
                peers=2,
                swarm_seeds=1,
                swarm_leechers=0,
                save_path=Path("/tmp"),
                content_path=Path("/tmp/release"),
            )

    clock = [0.0]

    def now() -> float:
        return clock[0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    controls = RunControls(sleep=sleep, clock=now)
    client = ControlledClient(
        StalledClient(),
        controls,
        lambda status: None,
        poll_interval=10.0,
        sleep=sleep,
        clock=now,
    )
    outcome = client.wait("a" * 40)
    assert outcome.reason == "stalled"
    assert clock[0] >= 30.0


def test_run_controls_hold_pauses_and_release_resumes():
    controls = RunControls()
    client = Client()
    controls.set_client(client)
    controls.set_active(Acquisition(id="acq", key="k", kind="track", title="t", artist="a"))
    controls.set_torrent("a" * 40)

    # UI calls only change desired state; the worker applies it while polling.
    controls.hold("track:deezer:1", "acq")
    assert client.pauses == []
    assert controls.is_held_acquisition("acq")
    assert controls.should_pause("a" * 40)
    controls.sync_torrent("a" * 40)
    assert client.pauses == ["a" * 40]

    controls.release("track:deezer:1")
    assert client.resumes == []
    assert not controls.is_held_acquisition("acq")
    controls.sync_torrent("a" * 40)
    assert client.resumes == ["a" * 40]


def test_global_pause_pauses_and_resumes_the_active_torrent():
    controls = RunControls()
    client = Client()
    controls.set_client(client)
    controls.set_active(Acquisition(id="acq", key="k", kind="track", title="t", artist="a"))
    controls.set_torrent("a" * 40)

    controls.pause_all()
    assert client.pauses == []
    assert controls.is_paused()
    controls.sync_torrent("a" * 40)
    assert client.pauses == ["a" * 40]
    controls.resume_all()
    assert client.resumes == []
    controls.sync_torrent("a" * 40)
    assert client.resumes == ["a" * 40]
    assert not controls.is_paused()


def test_import_cancel_is_scoped_to_the_active_acquisition():
    controls = RunControls()
    controls.set_active(Acquisition(id="acq", key="k", kind="track", title="t", artist="a"))
    controls.hold("other", "different")
    assert controls.cancel_import() is False
    controls.hold("track:deezer:1", "acq")
    assert controls.cancel_import() is True
    controls.release("track:deezer:1")
    assert controls.cancel_import() is False


class CapturingImporter:
    def __init__(self) -> None:
        self.options: ImportOptions | None = None

    def import_completed(self, complete, occurrences=None, *, options=None, **kwargs):
        self.options = options
        return None


def test_controlled_importer_injects_the_cancel_callback():
    controls = RunControls(held=["track:deezer:1"])
    controls.set_active(Acquisition(id="acq", key="k", kind="track", title="t", artist="a"))
    controls.hold("track:deezer:1", "acq")
    inner = CapturingImporter()
    wrapped = ControlledImporter(inner, ImportOptions(), controls)

    wrapped.import_torrent(None, [occurrence()])

    assert inner.options is not None
    assert inner.options.cancel is not None
    assert inner.options.cancel() is True


def test_retry_occurrences_requeues_failed_and_unmatched(tmp_path):
    queue = SqliteQueue(tmp_path / "q.sqlite3")
    try:
        queue.add_occurrences([occurrence()])
        queue.set_occurrence_status(
            "track:deezer:1", State.FAILED, reason="download failed"
        )
        row = queue.occurrence("track:deezer:1")
        assert row is not None and row.acquisition_id is not None
        queue.add_candidate(
            Candidate(
                acquisition_id=row.acquisition_id,
                release=Release(title="dead", info_hash="b" * 40),
                reason="download failed",
                attempts=2,
            )
        )
        assert retry_occurrences(queue) == 1
        row = queue.occurrence("track:deezer:1")
        assert row is not None and row.status is State.PENDING and row.reason is None
        assert queue.candidates(row.acquisition_id) == []
    finally:
        queue.close()


def test_worker_drains_the_queue_and_reports_done(tmp_path):
    db = tmp_path / "q.sqlite3"
    queue = SqliteQueue(db)
    queue.add_occurrences([occurrence()])
    queue.close()

    services = WorkerServices(
        indexer=Indexer(),
        client=Client(),
        importer=Importer(tmp_path / "library"),
        import_options=ImportOptions(),
    )
    app = DummyApp()
    worker = AcquisitionWorker(
        app,
        db,
        services,
        poll_interval=0.05,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            check = SqliteQueue(db)
            try:
                row = check.occurrence("track:deezer:1")
            finally:
                check.close()
            if row is not None and row.status is State.COMPLETE:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("worker did not complete the occurrence")
        assert any(
            event.kind == "runner"
            and event.progress is not None
            and event.progress.kind == "done"
            for event in app.events
        )
    finally:
        worker.stop()
        worker.join(timeout=3)
    assert not worker.is_alive()
