"""Regression tests for issue #72: changing download_dir updates root and queue.

``MainScreen.apply_settings()`` rebuilt services/importer on the new directory
but kept ``_root`` and ``_db_path`` pointing at the old library, leaving the
current session on the old queue DB and silently abandoning it on restart.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from textual.widgets import DataTable

from jukebox.queue import SqliteQueue

from quaver.app import QuaverApp
from quaver.settings import Settings, load as load_settings

from tui.tests.test_app import (
    TRACK1,
    add_occurrences,
    make_platform,
    occurrence,
)


def test_changing_download_dir_moves_queue_and_survives_restart(
    tmp_path, monkeypatch
):
    config = tmp_path / "config"
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(config))
    old_dir = tmp_path / "old"
    new_dir = tmp_path / "new"
    old_db = old_dir / ".queue.sqlite3"
    add_occurrences(old_db, [occurrence(TRACK1)])
    settings = Settings(download_dir=str(old_dir))

    async def first_session():
        app = QuaverApp(settings=settings, platforms={"deezer": make_platform()})
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            assert main._root == old_dir
            assert main._db_path == old_db
            assert main.query_one("#queue", DataTable).row_count == 2

            main._apply_settings(replace(settings, download_dir=str(new_dir)))
            await pilot.pause()

            assert main._root == new_dir
            assert main._db_path == new_dir / ".queue.sqlite3"
            assert not old_db.exists()
            queue = SqliteQueue(main._db_path)
            try:
                assert [item.key for item in queue.occurrences()] == [
                    occurrence(TRACK1).key
                ]
            finally:
                queue.close()
            assert main.query_one("#queue", DataTable).row_count == 2
            app.exit()

    asyncio.run(first_session())

    async def restarted_session():
        app = QuaverApp(
            settings=load_settings(), platforms={"deezer": make_platform()}
        )
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            assert main._root == new_dir
            assert main._db_path == new_dir / ".queue.sqlite3"
            assert main.query_one("#queue", DataTable).row_count == 2
            app.exit()

    asyncio.run(restarted_session())


def test_explicit_db_path_does_not_move_when_library_changes(tmp_path, monkeypatch):
    config = tmp_path / "config"
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(config))
    old_dir = tmp_path / "old"
    new_dir = tmp_path / "new"
    custom_db = tmp_path / "custom.sqlite3"
    add_occurrences(custom_db, [occurrence(TRACK1)])
    settings = Settings(download_dir=str(old_dir))
    app = QuaverApp(
        settings=settings,
        platforms={"deezer": make_platform()},
        db_path=custom_db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            main.apply_settings(replace(settings, download_dir=str(new_dir)))
            await pilot.pause()
            assert main._root == new_dir
            assert main._db_path == custom_db
            assert custom_db.exists()
            assert main.query_one("#queue", DataTable).row_count == 2
            app.exit()

    asyncio.run(scenario())
