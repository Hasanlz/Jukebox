"""Regression test for issue #39: playback without a backend must warn."""

from __future__ import annotations

import asyncio

from textual.widgets import Button, Static

from jukebox.domain import Track

from quaver.app import QuaverApp
from quaver.player import NullPlayer
from quaver.settings import Settings

from tui.tests.test_app import make_platform

TRACK = Track(
    id="1",
    title="Song",
    artist="Artist",
    album="Album",
    track_number=1,
    platform="deezer",
    native_id="1",
)


def test_null_player_playback_warns_and_leaves_the_bar_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    local = tmp_path / "library" / "track.flac"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"fLaC" + b"\x00" * 64)

    player = NullPlayer()
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        player=player,
        db_path=tmp_path / "q.sqlite3",
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            notifications = []
            main.notify = lambda message, **kwargs: notifications.append(
                (message, kwargs)
            )

            main._start_playback(local, TRACK)

            assert notifications
            message, kwargs = notifications[0]
            assert "mpv" in message and "ffplay" in message
            assert kwargs.get("severity") == "warning"

            # Static.content is a rich Text once the widget is mounted; the
            # bar is empty either way.
            assert str(main.query_one("#now-playing", Static).content) == ""
            assert main.query_one("#play-toggle", Button).label == "▶"
            assert main._playing_path is None
            assert main._spectrum._source == ""
            app.exit()

    asyncio.run(scenario())
