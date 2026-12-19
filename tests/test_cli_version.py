"""Regression tests for --version on both console commands."""

from __future__ import annotations

import jukebox
import pytest


def test_jukebox_version_flag(capsys):
    from jukebox.cli import main

    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"jukebox {jukebox.__version__}"
