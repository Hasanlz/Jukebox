"""Regression tests for issue #74: mpv startup fallback and honest play state.

A broken mpv exited immediately but ``_start_mpv`` polled the IPC socket for
five seconds without checking the child, then ``play()`` ignored the failed
``loadfile`` reply and reported a loaded, playing track.
"""

from __future__ import annotations

import asyncio
import os
import stat
import time

import pytest
from textual.widgets import Static

from jukebox.domain import Track

import quaver.player as player_module
from quaver.app import QuaverApp
from quaver.player import (
    FfplayPlayer,
    MpvPlayer,
    NullPlayer,
    PlayerState,
    detect_player,
)
from quaver.settings import Settings

from tui.tests.test_app import make_platform


def _script(path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell stub")
def test_failed_mpv_start_falls_back_promptly_without_waiting_five_seconds(
    tmp_path, monkeypatch
):
    bin_dir = tmp_path / "bin"
    _script(bin_dir / "mpv", "exit 1\n")
    monkeypatch.setenv("PATH", str(bin_dir))

    started = time.monotonic()
    player = detect_player()
    elapsed = time.monotonic() - started

    assert isinstance(player, NullPlayer)
    assert elapsed < 2.0


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell stub")
def test_failed_mpv_start_falls_back_to_ffplay(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _script(bin_dir / "mpv", "exit 1\n")
    _script(bin_dir / "ffplay", "exit 0\n")
    monkeypatch.setenv("PATH", str(bin_dir))

    player = detect_player()

    assert isinstance(player, FfplayPlayer)


def _bare_mpv() -> MpvPlayer:
    player = object.__new__(MpvPlayer)
    player._target = "/nonexistent/quaver.sock"
    player._proc = None
    player.state = PlayerState(backend="mpv")
    return player


def test_play_only_sets_loaded_after_a_successful_loadfile_reply(monkeypatch):
    player = _bare_mpv()
    monkeypatch.setattr(
        player, "_command", lambda command: {"error": "cannot open file"}
    )

    player.play("/missing.flac", "label")

    assert player.state.loaded is False
    assert "cannot open file" in player.state.error

    monkeypatch.setattr(player, "_command", lambda command: {"error": "success"})
    player.play("/music/track.flac", "label")

    assert player.state.loaded is True
    assert player.state.error == ""
    assert player.state.label == "label"


def test_start_mpv_removes_a_stale_socket_before_spawn(tmp_path, monkeypatch):
    stale = tmp_path / "quaver-mpv-stale.sock"
    stale.write_text("old", encoding="utf-8")
    player = _bare_mpv()
    player._target = str(stale)

    class FakeProc:
        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        assert not stale.exists()
        stale.write_text("fresh", encoding="utf-8")
        return FakeProc()

    monkeypatch.setattr(player_module.subprocess, "Popen", fake_popen)

    player._start_mpv()

    assert stale.read_text(encoding="utf-8") == "fresh"


def test_mpv_socket_names_are_unique(monkeypatch):
    targets: list[str] = []

    class FakeProc:
        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        target = next(
            arg.split("=", 1)[1]
            for arg in args
            if arg.startswith("--input-ipc-server=")
        )
        targets.append(target)
        return FakeProc()

    monkeypatch.setattr(player_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(MpvPlayer, "_target_available", lambda self: True)

    MpvPlayer()
    MpvPlayer()

    assert len(set(targets)) == 2


def test_app_surfaces_mpv_load_failure_as_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    local = tmp_path / "library" / "track.flac"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"fLaC" + b"\x00" * 64)

    class FailingPlayer(NullPlayer):
        def __init__(self):
            self.state = PlayerState(
                backend="mpv", error="mpv could not load the track: broken pipe"
            )

    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        player=FailingPlayer(),
        db_path=tmp_path / "q.sqlite3",
    )
    track = Track(
        id="1",
        title="Song",
        artist="Artist",
        album="Album",
        track_number=1,
        platform="deezer",
        native_id="1",
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            notifications = []
            main.notify = lambda message, **kwargs: notifications.append(
                (message, kwargs)
            )
            main._start_playback(local, track)

            assert notifications
            message, kwargs = notifications[0]
            assert "broken pipe" in message
            assert kwargs.get("severity") == "error"
            assert str(main.query_one("#now-playing", Static).content) == ""
            app.exit()

    asyncio.run(scenario())
