"""Regression test for issue #77: quaver must declare its jukebox dependency."""

from __future__ import annotations

import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_quaver_declares_jukebox_dependency():
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    requirements = data["project"]["dependencies"]
    names = [
        requirement.split(";")[0]
        .split("[")[0]
        .split(">=")[0]
        .split("==")[0]
        .split("<")[0]
        .split("~=")[0]
        .strip()
        .lower()
        for requirement in requirements
    ]
    assert "jukebox" in names
    metadata = data.get("tool", {}).get("hatch", {}).get("metadata", {})
    assert "allow-direct-references" not in metadata
