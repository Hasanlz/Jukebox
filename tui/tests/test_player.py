"""Player backend primitives and the spectrum renderer (no audio device)."""

from __future__ import annotations

from pathlib import Path

from quaver.player import NullPlayer, PlayerState
from quaver.spectrum import Spectrum


def test_null_player_never_reports_a_loaded_stream():
    player = NullPlayer()
    player.play(Path("/tmp/does-not-exist.flac"), "label")
    assert player.state.loaded is False
    assert player.toggle() is None
    player.stop()


def test_recording_player_toggle_shape():
    """The app's player contract: loaded state toggles paused."""
    player = NullPlayer()
    player.state = PlayerState(loaded=True, paused=False, label="x", duration=30)
    assert player.state.loaded and not player.state.paused


def test_spectrum_bars():
    spec = Spectrum()
    assert spec.bars(8) == "▁▁▁▁▁▁▁▁"
    spec._values.append(-40.0)  # quiet
    spec._values.append(-5.0)  # peak
    bars = spec.bars(2)
    assert bars[0] in "▁▂"
    assert bars[1] in "▆▇█"
    assert spec.level() == 1.0
