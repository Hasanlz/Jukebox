"""Regression test for issue #40: player time clears when playback stops."""

from __future__ import annotations

import asyncio

from textual.widgets import Static

from jukebox.domain import Track

from quaver.app import QuaverApp
from quaver.player import PlayerState
from quaver.settings import Settings

from tui.tests.test_app import RecordingPlayer, make_platform

TRACK = Track(
    id="1",
    title="Song",
    artist="Artist",
    album="Album",
    track_number=1,
    platform="deezer",
    native_id="1",
)


def make_app(tmp_path, player):
    return QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        player=player,
        db_path=tmp_path / "q.sqlite3",
    )


def test_player_time_clears_after_stop_or_end_of_file(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    local = tmp_path / "library" / "track.flac"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"fLaC" + b"\x00" * 64)

    player = RecordingPlayer()
    app = make_app(tmp_path, player)

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            player_time = main.query_one("#player-time", Static)

            main._start_playback(local, TRACK)
            player.state.position = 12.0
            main._refresh_player()
            assert player_time.content == "0:12 / 0:30"

            # Explicit stop clears the elapsed text.
            player.stop()
            main._refresh_player()
            assert player_time.content == ""

            # Natural end-of-file (the backend drops its loaded state) too.
            main._start_playback(local, TRACK)
            player.state.position = 7.0
            main._refresh_player()
            assert player_time.content == "0:07 / 0:30"
            player.state = PlayerState()
            main._refresh_player()
            assert player_time.content == ""
            app.exit()

    asyncio.run(scenario())
