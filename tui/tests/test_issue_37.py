"""Regression test for issue #37: --db under a missing parent directory."""

from __future__ import annotations

import asyncio

from quaver.app import MainScreen, QuaverApp
from quaver.settings import Settings


def test_db_path_with_missing_parent_directory_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db_path = tmp_path / "does" / "not" / "exist" / "q.sqlite3"
    assert not db_path.parent.exists()
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={},
        db_path=db_path,
    )

    async def scenario():
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, MainScreen)
            assert db_path.parent.is_dir()
            assert db_path.exists()
            app.exit()

    asyncio.run(scenario())
