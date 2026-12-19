"""Regression test for issue #71: debug key logging must never record secrets.

When ``QUAVER_DEBUG_KEYS=1`` was set, ``QuaverApp.on_event`` appended every key
and paste to ``<config>/keys.log`` with default permissions and no redaction,
capturing passwords and API keys typed in the settings modal.
"""

from __future__ import annotations

import asyncio

from textual.widgets import Input

from quaver.app import QuaverApp
from quaver.login import ServiceSettingsScreen
from quaver.settings import Settings


def test_debug_keys_flag_does_not_log_password_keystrokes(tmp_path, monkeypatch):
    config = tmp_path / "config"
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(config))
    monkeypatch.setenv("QUAVER_DEBUG_KEYS", "1")
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={},
        db_path=tmp_path / "q.sqlite3",
    )

    async def scenario():
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            screen = ServiceSettingsScreen(Settings(download_dir=str(tmp_path / "music")))
            app.push_screen(screen)
            await pilot.pause()
            password = screen.query_one("#qbittorrent-password", Input)
            password.focus()
            await pilot.press(*list("secret"))
            await pilot.pause()
            assert password.value == "secret"
            app.exit()

    asyncio.run(scenario())

    assert not (config / "keys.log").exists()
    assert list(config.rglob("keys.log")) == []
