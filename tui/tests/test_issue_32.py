"""Regression tests for issue #32: the layout must fit standard terminals."""

from __future__ import annotations

import asyncio

import pytest

from quaver.app import QuaverApp
from quaver.login import ServiceSettingsScreen
from quaver.settings import Settings
from tui.tests.test_app import make_platform


def _assert_inside(screen, selector: str, width: int, height: int) -> None:
    region = screen.query_one(selector).region
    assert region.width > 0, f"{selector} has no width: {region}"
    assert region.height > 0, f"{selector} has no height: {region}"
    assert region.x >= 0 and region.y >= 0, f"{selector} starts off-screen: {region}"
    assert region.right <= width, f"{selector} overflows the right edge: {region}"
    assert region.bottom <= height, f"{selector} overflows the bottom edge: {region}"


@pytest.mark.parametrize("size", [(80, 24), (120, 35)])
def test_main_screen_controls_fit_standard_terminals(
    tmp_path, monkeypatch, size
):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
    )

    async def scenario():
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            main = app.screen
            width, height = size
            for selector in (
                "#url",
                "#find",
                "#add",
                "#pause",
                "#retry",
                "#settings",
                "#play-toggle",
                "#vol-down",
                "#vol-up",
                "#counts",
            ):
                _assert_inside(main, selector, width, height)
            # The now-playing label must keep room for the track title even
            # when it is still empty at startup.
            _assert_inside(main, "#now-playing", width, height)
            assert main.query_one("#now-playing").region.width > 1
            app.exit()

    asyncio.run(scenario())


def test_settings_modal_fits_an_80x24_terminal(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    settings = Settings(download_dir=str(tmp_path / "music"))
    app = QuaverApp(settings=settings, platforms={"deezer": make_platform()})

    async def scenario():
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            screen = ServiceSettingsScreen(settings)
            app.push_screen(screen)
            await pilot.pause()
            _assert_inside(screen, "#service-box", 80, 24)
            # The primary actions stay pinned below the scrolling fields.
            for selector in (
                "#save",
                "#cancel",
                "#test-indexer",
                "#test-qbittorrent",
            ):
                _assert_inside(screen, selector, 80, 24)
            assert screen.query_one("#service-fields").region.height > 0
            app.exit()

    asyncio.run(scenario())
