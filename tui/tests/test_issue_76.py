"""Regression tests for issue #76: qBittorrent controls stay off the UI thread.

UI actions used to call client.pause()/resume() synchronously while holding the
controls lock, freezing the Textual event loop on slow qBittorrent calls.  Stop
also resumed every torrent the TUI had paused, changing user-paused state.
"""

from __future__ import annotations

import asyncio
import threading
import time

from jukebox.queue._model import Acquisition

from quaver.app import QuaverApp
from quaver.settings import Settings
from quaver.worker import RunControls

from tui.tests.test_app import (
    TRACK1,
    FakeClient,
    FakeImporter,
    FakeIndexer,
    add_occurrences,
    make_platform,
    occurrence,
    release,
    wait_for,
)


def _acquisition() -> Acquisition:
    return Acquisition(id="acq", key="k", kind="track", title="t", artist="a")


class Client:
    def __init__(self) -> None:
        self.pauses: list[str] = []
        self.resumes: list[str] = []
        self.threads: list[int] = []

    def pause(self, info_hash: str) -> None:
        self.threads.append(threading.get_ident())
        self.pauses.append(info_hash)

    def resume(self, info_hash: str) -> None:
        self.threads.append(threading.get_ident())
        self.resumes.append(info_hash)


def test_ui_controls_only_mutate_state_and_never_call_client():
    controls = RunControls()
    client = Client()
    controls.set_client(client)
    controls.set_active(_acquisition())
    controls.set_torrent("a" * 40)

    controls.pause_all()
    controls.hold("track:deezer:1", "acq")
    controls.release("track:deezer:1")
    controls.resume_all()

    assert client.pauses == []
    assert client.resumes == []


def test_client_io_runs_on_the_worker_thread_without_holding_the_lock():
    entered = threading.Event()
    release_io = threading.Event()
    client_threads: list[int] = []

    class SlowClient:
        def pause(self, info_hash: str) -> None:
            client_threads.append(threading.get_ident())
            entered.set()
            assert release_io.wait(2)

    controls = RunControls()
    controls.set_client(SlowClient())
    controls.set_active(_acquisition())
    controls.set_torrent("a" * 40)
    controls.pause_all()

    worker = threading.Thread(target=lambda: controls.sync_torrent("a" * 40))
    worker.start()
    assert entered.wait(2)

    # While pause blocks on HTTP, other control mutations must stay responsive.
    started = time.monotonic()
    controls.hold("other", "acq-2")
    assert time.monotonic() - started < 0.5
    release_io.set()
    worker.join(2)

    assert client_threads == [worker.ident]


def test_stop_does_not_resume_torrents_paused_by_the_tui():
    controls = RunControls()
    client = Client()
    controls.set_client(client)
    controls.set_active(_acquisition())
    controls.set_torrent("a" * 40)
    controls.pause_all()
    controls.sync_torrent("a" * 40)
    assert client.pauses == ["a" * 40]

    controls.stop()

    assert controls.stopped()
    assert client.resumes == []
    assert controls.should_pause("a" * 40) is True


class SlowPauseClient(FakeClient):
    def __init__(self) -> None:
        super().__init__(blocking=True)
        self.pause_threads: list[int] = []

    def pause(self, info_hash: str) -> None:
        self.pause_threads.append(threading.get_ident())
        time.sleep(0.3)
        super().pause(info_hash)


def test_toggle_pause_does_not_block_the_textual_event_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])
    client = SlowPauseClient()
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        client=client,
        importer=FakeImporter(tmp_path / "library"),
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            await wait_for(lambda: client.status_calls > 0)
            ui_thread = threading.get_ident()

            started = time.monotonic()
            main.action_toggle_pause()
            elapsed = time.monotonic() - started
            assert elapsed < 0.2
            assert client.pauses == []  # applied asynchronously by the worker

            await wait_for(lambda: bool(client.pauses))
            assert client.pause_threads
            assert client.pause_threads[0] != ui_thread
            client.finish = True
            main.action_toggle_pause()
            await wait_for(
                lambda: main._row_states.get("occ:track:deezer:1") == "complete"
            )
            app.exit()

    asyncio.run(scenario())
