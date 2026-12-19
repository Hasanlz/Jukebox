"""Regression test for --version on the quaver CLI."""

from __future__ import annotations

import quaver
import pytest


def test_quaver_version_flag(capsys):
    from quaver.cli import main

    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"quaver {quaver.__version__}"
