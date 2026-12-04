"""Regression tests for issue #35.

The queue counter walked every row state, so each acquisition header was counted
as if it were a wanted track.  Completion also counted the header before its
state had been refreshed.
"""

from __future__ import annotations

import asyncio

from textual.widgets import Static

from jukebox.queue import SqliteQueue
from jukebox.queue._model import State
from quaver.app import QuaverApp
from quaver.settings import Settings

from tui.tests.test_app import (
    TRACK1,
    TRACK2,
    add_occurrences,
    make_platform,
    occurrence,
)


def counts_text(main) -> str:
    return main.query_one("#counts", Static).content


def run_app(db, tmp_path, scenario):
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=db,
    )

    async def wrapped():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            # on_mount can run before the counter widget is mounted, so ask for
            # the initial count explicitly (queueing does this while running).
            app.screen._update_counts()
            scenario(app.screen)
            app.exit()

    asyncio.run(wrapped())


def test_one_track_counts_once(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])

    def scenario(main):
        assert counts_text(main) == "queued 1  ·  done 0  ·  failed 0"

    run_app(db, tmp_path, scenario)


def test_two_track_album_counts_its_tracks(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1), occurrence(TRACK2)])

    def scenario(main):
        assert counts_text(main) == "queued 2  ·  done 0  ·  failed 0"

    run_app(db, tmp_path, scenario)


def test_completed_queue_counts_only_done_tracks(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    t1 = occurrence(TRACK1)
    add_occurrences(db, [t1])
    queue = SqliteQueue(db)
    try:
        queue.complete_occurrence(t1.key, str(tmp_path / "library" / "one.flac"))
        queue.set_acquisition_state(t1.acquisition_id, State.COMPLETE)
    finally:
        queue.close()

    def scenario(main):
        assert counts_text(main) == "queued 0  ·  done 1  ·  failed 0"

    run_app(db, tmp_path, scenario)
