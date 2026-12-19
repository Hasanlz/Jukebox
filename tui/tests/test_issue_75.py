"""Regression tests for issue #75: ffplay probe races, toggle and stop cleanup."""

from __future__ import annotations

import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

import quaver.player as player_module
from quaver.player import FfplayPlayer, PlayerState


class RunningProc:
    pid = 12345

    def __init__(self) -> None:
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def _loaded_player(proc=None) -> FfplayPlayer:
    player = FfplayPlayer()
    player._proc = proc or RunningProc()
    player.state = PlayerState(loaded=True, paused=False, label="x", backend="ffplay")
    return player


def test_stale_ffprobe_result_cannot_overwrite_a_newer_track_duration(
    monkeypatch,
):
    a_started = threading.Event()
    release_a = threading.Event()
    a_done = threading.Event()
    b_done = threading.Event()

    def fake_run(args, **kwargs):
        source = args[-1]
        if source == "A":
            a_started.set()
            assert release_a.wait(5)
            a_done.set()
            return SimpleNamespace(stdout="100\n")
        b_done.set()
        return SimpleNamespace(stdout="200\n")

    procs: list[RunningProc] = []

    def fake_popen(*args, **kwargs):
        proc = RunningProc()
        procs.append(proc)
        return proc

    monkeypatch.setattr(player_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(player_module.subprocess, "run", fake_run)
    player = FfplayPlayer()
    player._ffprobe = "/fake/ffprobe"

    player.play("A", "first")
    assert a_started.wait(2)

    player.play("B", "second")
    assert b_done.wait(2)
    deadline = time.monotonic() + 2
    while player.state.duration != 200.0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert player.state.duration == 200.0

    # Let A's slow probe finish; its result must be ignored.
    release_a.set()
    assert a_done.wait(2)
    time.sleep(0.1)
    assert player.state.duration == 200.0
    player.stop()


@pytest.mark.parametrize("failure", ["getpgid", "killpg"])
def test_toggle_survives_process_exiting_before_signal(
    monkeypatch, failure
):
    class RacingProc:
        pid = 12345

        def __init__(self) -> None:
            self.polls = 0

        def poll(self):
            self.polls += 1
            return None if self.polls == 1 else 1

    proc = RacingProc()
    player = _loaded_player(proc)

    if failure == "getpgid":
        monkeypatch.setattr(
            player_module.os,
            "getpgid",
            lambda pid: (_ for _ in ()).throw(ProcessLookupError()),
        )
    else:
        monkeypatch.setattr(player_module.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(
            player_module.os,
            "killpg",
            lambda pgid, sig: (_ for _ in ()).throw(OSError("gone")),
        )

    assert player.toggle() is None
    assert player._proc is None
    assert player.state.loaded is False


def test_stop_kills_a_child_that_ignores_terminate(monkeypatch):
    class HangingProc:
        pid = 12345

        def __init__(self) -> None:
            self.returncode = None
            self.killed = False
            self.wait_calls = 0

        def poll(self):
            return self.returncode

        def terminate(self):
            pass

        def kill(self):
            self.killed = True
            self.returncode = -9

        def wait(self, timeout=None):
            self.wait_calls += 1
            if self.returncode is None:
                raise subprocess.TimeoutExpired(cmd="ffplay", timeout=timeout or 0)
            return self.returncode

    proc = HangingProc()
    player = _loaded_player(proc)
    monkeypatch.setattr(player_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(player_module.os, "killpg", lambda pgid, sig: None)

    player.stop()

    assert proc.killed is True
    assert proc.wait_calls == 2
    assert player._proc is None
    assert player.state.loaded is False
