"""Service settings screen: pass/fail probes without a network."""

from __future__ import annotations

import asyncio
import time

from textual.widgets import Label

from quaver.app import MainScreen, QuaverApp
from quaver.login import ServiceSettingsScreen
from quaver.settings import Settings


async def wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met before timeout")


def test_service_settings_tests_both_services(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    settings = Settings(download_dir=str(tmp_path / "music"))
    calls: list[str] = []

    def indexer_probe(snapshot: Settings) -> str:
        calls.append("indexer")
        return "indexer OK (2 categories)"

    def client_probe(snapshot: Settings) -> str:
        calls.append("qbittorrent")
        return "qBittorrent OK (5.0.2)"

    async def scenario():
        app = QuaverApp(settings=settings)
        async with app.run_test(size=(120, 100)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, MainScreen)
            screen = ServiceSettingsScreen(
                settings,
                indexer_probe=indexer_probe,
                client_probe=client_probe,
            )
            app.push_screen(screen)
            await pilot.pause()
            result = screen.query_one("#test-result", Label)

            screen._start_test("indexer")
            await wait_for(lambda: "PASS" in str(result.render()))
            assert "indexer OK" in str(result.render())

            screen._start_test("qbittorrent")
            await wait_for(lambda: "qBittorrent OK" in str(result.render()))
            assert "PASS" in str(result.render())
            assert calls == ["indexer", "qbittorrent"]
            app.exit()

    asyncio.run(scenario())


def test_service_settings_reports_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    settings = Settings(download_dir=str(tmp_path / "music"))

    def failing(snapshot: Settings) -> str:
        raise ValueError("connection refused")

    async def scenario():
        app = QuaverApp(settings=settings)
        async with app.run_test(size=(120, 100)) as pilot:
            await pilot.pause()
            screen = ServiceSettingsScreen(
                settings,
                indexer_probe=failing,
                client_probe=failing,
            )
            app.push_screen(screen)
            await pilot.pause()
            result = screen.query_one("#test-result", Label)
            screen._start_test("indexer")
            await wait_for(lambda: "FAIL" in str(result.render()))
            assert "connection refused" in str(result.render())
            app.exit()

    asyncio.run(scenario())


def test_save_returns_edited_service_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    settings = Settings(download_dir=str(tmp_path / "music"))
    saved: list[Settings] = []

    async def scenario():
        app = QuaverApp(settings=settings)
        async with app.run_test(size=(120, 100)) as pilot:
            await pilot.pause()
            screen = ServiceSettingsScreen(settings)
            app.push_screen(screen, callback=saved.append)
            await pilot.pause()
            screen.query_one("#indexer-url").value = "http://prowlarr:9696/1/api"
            screen.query_one("#indexer-api-key").value = "key"
            screen.query_one("#qbittorrent-url").value = "http://qb:8080"
            screen.query_one("#qbittorrent-username").value = "user"
            screen.query_one("#qbittorrent-password").value = "pw"
            screen.action_save()
            await wait_for(lambda: bool(saved))
            app.exit()

    asyncio.run(scenario())
    assert saved[0].indexer_url == "http://prowlarr:9696/1/api"
    assert saved[0].qbittorrent_username == "user"
    assert saved[0].qbittorrent_password == "pw"
