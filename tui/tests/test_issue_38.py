"""Regression test for issue #38: the spectrum ffmpeg child is stopped on exit."""

from __future__ import annotations

import asyncio

from quaver.app import QuaverApp
from quaver.settings import Settings


class FakeSpectrum:
    def __init__(self) -> None:
        self.closed = False
        self.stopped = False

    def close(self) -> None:
        self.closed = True
        self.stop()

    def stop(self) -> None:
        self.stopped = True

    def bars(self, width: int) -> str:
        return " " * width

    def start(self, source: str) -> None:
        pass


def test_spectrum_is_closed_when_the_app_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={},
        db_path=tmp_path / "q.sqlite3",
    )

    async def scenario():
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            fake = FakeSpectrum()
            app.screen._spectrum = fake
            app.exit()
            await pilot.pause()
        return fake

    fake = asyncio.run(scenario())
    assert fake.closed is True
    assert fake.stopped is True
