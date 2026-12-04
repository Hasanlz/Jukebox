"""Regression test for issue #41: replaced service bundles are closed once."""

from __future__ import annotations

import asyncio
import time

from jukebox.torrent import ImportOptions

from quaver.app import QuaverApp
from quaver.settings import Settings
from quaver.worker import WorkerServices


class Closable:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class Importer:
    def import_torrent(self, *args, **kwargs):
        return None


async def wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met before timeout")


def test_settings_change_rebuilds_once_and_closes_every_bundle(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    made: list[WorkerServices] = []

    def factory(settings=None) -> WorkerServices:
        services = WorkerServices(
            indexer=Closable(),
            client=Closable(),
            importer=Importer(),
            import_options=ImportOptions(),
            torrent_root=tmp_path / "torrents",
        )
        made.append(services)
        return services

    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={},
        db_path=tmp_path / "q.sqlite3",
    )
    app.build_services = factory

    async def scenario():
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            # The Select's initial Changed echo must not trigger a rebuild.
            assert len(made) == 1
            first = made[0]

            app.screen.apply_settings(
                Settings(download_dir=str(tmp_path / "music"), quality="cd")
            )
            await wait_for(lambda: first.indexer.closed == 1)
            await pilot.pause()
            # One explicit save produces exactly one new bundle, and the
            # replaced bundle's clients are closed.
            assert len(made) == 2
            assert first.indexer.closed == 1
            assert first.client.closed == 1
            app.exit()
            await pilot.pause()

    asyncio.run(scenario())

    # Shutdown closes the current bundle; every bundle is closed exactly once.
    assert [(item.indexer.closed, item.client.closed) for item in made] == [
        (1, 1) for _ in made
    ]
