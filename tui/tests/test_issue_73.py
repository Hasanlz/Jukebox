"""Regression test for issue #73: a stale URL preview must not win.

Threaded previews cannot be aborted when Textual cancels the exclusive worker.
Without a request token, a slow older preview posted ``Previewed`` after a newer
one and overwrote the newer occurrences, so Enter/Download queued the wrong URL.
"""

from __future__ import annotations

import asyncio
import threading

from textual.widgets import DataTable, Input, LoadingIndicator

from jukebox.domain import Track
from jukebox.intake import IntakeItem, IntakeResult

import quaver.app as app_module
from quaver.app import QuaverApp
from quaver.settings import Settings

from tui.tests.test_app import make_platform, wait_for


def _track(native_id: str, title: str) -> Track:
    return Track(
        id=native_id,
        title=title,
        artist="Artist",
        album="Album",
        track_number=1,
        platform="deezer",
        native_id=native_id,
    )


def test_slow_older_preview_does_not_replace_newer_preview(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    first_url = "https://www.deezer.com/track/111"
    second_url = "https://www.deezer.com/track/222"
    first_started = threading.Event()
    release_first = threading.Event()
    first_returned = threading.Event()

    def fake_collect(urls, platforms=None):
        url = urls[0]
        if url == first_url:
            first_started.set()
            assert release_first.wait(5)
            first_returned.set()
            track = _track("111", "First Song")
        else:
            track = _track("222", "Second Song")
        item = IntakeItem(
            url=url,
            platform="deezer",
            kind="track",
            native_id=track.native_id or track.id,
            metadata=track,
            tracks=[track],
        )
        return IntakeResult(items=[item])

    monkeypatch.setattr(app_module, "collect", fake_collect)
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=tmp_path / "q.sqlite3",
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            url = main.query_one("#url", Input)

            url.value = first_url
            main.preview_url()
            await wait_for(first_started.is_set)

            # Second preview replaces the first while the first is blocked.
            url.value = second_url
            main.preview_url()
            await wait_for(lambda: main._preview_url == second_url)
            assert [item.track.title for item in main._preview_occurrences] == [
                "Second Song"
            ]

            # Let the older worker finish and post its stale Previewed message.
            release_first.set()
            await wait_for(first_returned.is_set)
            await asyncio.sleep(0.2)
            await pilot.pause()

            assert main._preview_url == second_url
            assert [item.track.title for item in main._preview_occurrences] == [
                "Second Song"
            ]
            table = main.query_one("#results", DataTable)
            rendered = [
                str(table.get_row_at(index)[1])
                for index in range(table.row_count)
            ]
            assert any("Second Song" in row for row in rendered)
            assert not any("First Song" in row for row in rendered)
            assert main.query_one("#searching", LoadingIndicator).display is False
            app.exit()

    asyncio.run(scenario())
