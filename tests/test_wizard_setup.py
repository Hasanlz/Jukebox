"""Regression tests for the setup wizard and bootstrap scripts."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_wizard():
    spec = importlib.util.spec_from_file_location("jukebox_wizard_test", ROOT / "wizard.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def wizard(monkeypatch):
    module = _load_wizard()
    monkeypatch.setattr(module, "DEFAULTS", False)
    monkeypatch.setattr(module, "NO_TEST", False)
    monkeypatch.setattr(module, "skipped", [])
    monkeypatch.setattr(module, "written", [])
    return module


# -- issue 63: Enter at a pause prompt continues, EOF cancels ---------------


def test_pause_accepts_enter(wizard, monkeypatch):
    monkeypatch.setattr(wizard, "_read", lambda prompt="": "")
    cancelled = []
    monkeypatch.setattr(wizard, "cancel", lambda: cancelled.append(True))
    wizard.pause("Ready to start?")
    wizard.pause("Press Enter to continue")
    assert cancelled == []


def test_pause_cancels_on_eof(wizard, monkeypatch):
    monkeypatch.setattr(wizard, "_read", lambda prompt="": None)
    with pytest.raises(SystemExit) as excinfo:
        wizard.pause("Ready to start?")
    assert excinfo.value.code == 130


def test_read_distinguishes_empty_line_from_eof(wizard, monkeypatch):
    class Handle:
        def __init__(self, line):
            self.line = line

        def readline(self):
            return self.line

    monkeypatch.setattr(wizard, "_tty", lambda: Handle("\n"))
    assert wizard._read() == ""
    monkeypatch.setattr(wizard, "_tty", lambda: Handle(""))
    assert wizard._read() is None


