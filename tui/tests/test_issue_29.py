"""Regression test for issue #29: Download did nothing after Find.

Find clears the URL input but keeps the preview on screen.  The Download
button (and Enter in the now-empty URL box) read the empty input and returned
before looking at the preview, so the visible preview could not be queued.
"""

from __future__ import annotations

import asyncio

from textual.widgets import DataTable, Input

from jukebox.queue import SqliteQueue
from quaver.app import QuaverApp
from quaver.settings import Settings

from tui.tests.test_app import FakeIndexer, make_platform, release, wait_for

URL = "https://www.deezer.com/album/101"


def _make_app(tmp_path, db):
    return QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        db_path=db,
    )


def test_download_button_queues_the_visible_preview(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    app = _make_app(tmp_path, db)

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            url = main.query_one("#url", Input)
            url.value = URL
            url.focus()
            await pilot.click("#find")

            table = main.query_one("#results", DataTable)
            await wait_for(lambda: table.row_count >= 3)
            assert url.value == ""  # Find cleared the input

            # Do not touch the URL input: click Download on the preview.
            await pilot.click("#add")
            await wait_for(lambda: main._queue_table.row_count == 3)

            queue = SqliteQueue(db)
            try:
                assert len(queue.occurrences()) == 2
            finally:
                queue.close()
            app.exit()

    asyncio.run(scenario())


def test_enter_in_the_empty_url_box_queues_the_visible_preview(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    app = _make_app(tmp_path, db)

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            url = main.query_one("#url", Input)
            url.value = URL
            url.focus()
            await pilot.click("#find")

            table = main.query_one("#results", DataTable)
            await wait_for(lambda: table.row_count >= 3)
            assert url.value == ""

            url.focus()
            await pilot.press("enter")
            await wait_for(lambda: main._queue_table.row_count == 3)

            queue = SqliteQueue(db)
            try:
                assert len(queue.occurrences()) == 2
            finally:
                queue.close()
            app.exit()

    asyncio.run(scenario())
