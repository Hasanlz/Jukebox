"""Regression test for issue #34: startup log lines and counts survive on_mount."""

from __future__ import annotations

import asyncio

from textual.widgets import RichLog, Static, TabbedContent

from quaver.app import MainScreen, QuaverApp
from quaver.settings import Settings


def test_startup_log_and_counts_are_visible_after_mount(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={},
        db_path=tmp_path / "q.sqlite3",
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            assert isinstance(main, MainScreen)
            counts = main.query_one("#counts", Static)
            assert "queued 0  ·  done 0  ·  failed 0" in str(counts.content)

            # The Log tab is hidden at startup, so RichLog defers the writes
            # until it is first laid out.  Opening it must reveal the startup
            # lines that on_mount produced.
            main.query_one("#tabs", TabbedContent).active = "log-pane"
            await pilot.pause()
            log = main.query_one("#log", RichLog)
            text = "\n".join(str(line) for line in log.lines)
            assert "library:" in text
            assert "configure the indexer" in text
            app.exit()

    asyncio.run(scenario())

