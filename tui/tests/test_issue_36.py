"""Regression test for issue #36: ffplay position across pause and resume."""

from __future__ import annotations

from unittest import mock

import pytest

import quaver.player as player_module
from quaver.player import FfplayPlayer, PlayerState


class FakeProc:
    """A running child process that never exits during the test."""

    pid = 12345

    def poll(self):
        return None


class FakeClock:
    """A monotonic clock the test advances by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make_loaded_player() -> FfplayPlayer:
    # Build the backend without spawning ffplay; only poll()/toggle() are
    # under test.
    player = FfplayPlayer()
    player._proc = FakeProc()
    player.state = PlayerState(
        loaded=True, paused=False, label="x", backend="ffplay"
    )
    player._started_at = 0.0
    player._paused_elapsed = 0.0
    player._paused_since = None
    return player


def test_position_survives_pause_and_resume_without_double_counting():
    clock = FakeClock()
    player = make_loaded_player()

    with (
        mock.patch.object(player_module.time, "monotonic", clock),
        mock.patch.object(player_module.os, "killpg"),
        mock.patch.object(player_module.os, "getpgid", lambda pid: pid),
    ):
        clock.now = 10.0
        assert player.poll().position == pytest.approx(10.0)

        # Pause at 10s, then let ten seconds of wall time pass.
        clock.now = 10.0
        assert player.toggle() is True
        clock.now = 20.0
        assert player.poll().position == pytest.approx(10.0)

        # Resume at 20s: the pause must be excluded from elapsed time.
        clock.now = 20.0
        assert player.toggle() is False
        clock.now = 21.0
        assert player.poll().position == pytest.approx(11.0)
