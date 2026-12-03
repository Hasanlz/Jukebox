"""Regression tests for issue #31: persisted holds must not cancel imports.

A hold loaded from the sidecar store after a restart has no acquisition owner
(``RunControls(held=[...])`` stores ``{key: None}``).  An ownerless hold only
excludes its own occurrence from planning; it must never be treated as
belonging to whichever acquisition happens to be active.
"""

from __future__ import annotations

from jukebox.queue._model import Acquisition
from jukebox.torrent import ImportOptions

from quaver.worker import ControlledImporter, RunControls


def acquisition(acquisition_id: str) -> Acquisition:
    return Acquisition(
        id=acquisition_id,
        key=f"key-{acquisition_id}",
        kind="track",
        title="t",
        artist="a",
    )


class CapturingImporter:
    def __init__(self) -> None:
        self.options: ImportOptions | None = None

    def import_completed(self, complete, occurrences=None, *, options=None, **kwargs):
        self.options = options
        return None


def test_persisted_hold_does_not_cancel_another_acquisition():
    # This is exactly what MainScreen._start_worker builds after a restart.
    controls = RunControls(held=["track:deezer:1"])
    controls.set_active(acquisition("acq_b"))

    assert controls.is_held_acquisition("acq_b") is False
    assert controls.cancel_import() is False


def test_persisted_hold_does_not_cancel_an_import():
    controls = RunControls(held=["track:deezer:1"])
    controls.set_active(acquisition("acq_b"))
    inner = CapturingImporter()
    wrapped = ControlledImporter(inner, ImportOptions(), controls)

    wrapped.import_torrent(None, [])

    assert inner.options is not None
    assert inner.options.cancel is not None
    assert inner.options.cancel() is False


def test_ownerless_hold_does_not_cancel_without_an_active_acquisition():
    controls = RunControls(held=["track:deezer:1"])

    assert controls.cancel_import() is False


def test_resolved_hold_still_cancels_its_own_acquisition():
    controls = RunControls()
    controls.set_active(acquisition("acq_a"))
    controls.hold("track:deezer:1", "acq_a")

    assert controls.cancel_import() is True
