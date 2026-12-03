"""Regression tests for issue #27: queue key bindings crashed on DataTable.

Textual's ``DataTable`` has no ``cursor_row_key`` property, so pressing
``enter``, ``h`` or ``space`` while the queue table was focused raised
``AttributeError`` and killed the app.  An empty queue crashed too because the
row key was read before checking whether the table had rows.
"""

from __future__ import annotations

import asyncio

from textual.widgets import DataTable

from quaver.app import QuaverApp
from quaver.settings import Settings

from tui.tests.test_app import TRACK1, add_occurrences, make_platform, occurrence


def _make_app(tmp_path, db):
    return QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=db,
    )


def test_queue_keys_hold_and_resume_the_selected_row(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])
    app = _make_app(tmp_path, db)

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            table = main.query_one("#queue", DataTable)
            table.focus()
            # Row 0 is the acquisition header, row 1 the occurrence.
            table.move_cursor(row=1)

            await pilot.press("h")
            assert main._row_states["occ:track:deezer:1"] == "held"

            await pilot.press("h")
            assert main._row_states["occ:track:deezer:1"] == "pending"

            # space on a not-yet-imported row must not crash either.
            await pilot.press("space")

            table.move_cursor(row=1)
            await pilot.press("enter")
            assert main._row_states["occ:track:deezer:1"] == "held"
            app.exit()

    asyncio.run(scenario())


def test_queue_keys_on_an_empty_table_do_not_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    app = _make_app(tmp_path, db)

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            table = main.query_one("#queue", DataTable)
            assert table.row_count == 0
            table.focus()

            await pilot.press("h")
            await pilot.press("space")
            await pilot.press("enter")
            await pilot.pause()

            assert main._selected_occurrence_key() is None
            app.exit()

    asyncio.run(scenario())
