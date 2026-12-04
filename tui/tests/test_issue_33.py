"""Regression tests for issue #33.

Acquisition header rows used to be recomputed from occurrence rows, which only
ever report terminal states, so a live download was overwritten back to the
pending glyph immediately after the ``downloading`` event arrived.
"""

from __future__ import annotations

import asyncio

from textual.widgets import DataTable

from quaver.app import QuaverApp
from quaver.settings import Settings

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


def test_acquisition_header_shows_downloading_not_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])
    client = FakeClient(blocking=True)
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
            await wait_for(lambda: client.status_calls > 3)
            acq_row = next(
                key for key in main._row_states if key.startswith("acq:")
            )
            assert main._row_states[acq_row] == "downloading"
            table = main.query_one("#queue", DataTable)
            assert str(table.get_row(acq_row)[0]) == "⬇"

            client.finish = True
            await wait_for(
                lambda: main._row_states.get(acq_row) == "complete"
            )
            app.exit()

    asyncio.run(scenario())
