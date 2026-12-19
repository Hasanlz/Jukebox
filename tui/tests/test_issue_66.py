"""Regression tests for issue #66: settings secrets must be written atomically.

``quaver.settings.save()` and ``wizard.save_settings()`` used ``Path.write_text``
followed by ``chmod(0600)``.  With a normal umask the file was group/world
readable while it contained the indexer key and qBittorrent password, and a
crash mid-write left truncated JSON that ``load()`` treated as defaults.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

from quaver import settings as settings_module
from quaver.settings import Settings, load, save

ROOT = Path(__file__).resolve().parents[2]


def _load_wizard():
    spec = importlib.util.spec_from_file_location(
        "jukebox_wizard_issue66", ROOT / "wizard.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_save_creates_private_directory_and_file(tmp_path):
    config = tmp_path / "config"
    path = config / "settings.json"

    save(Settings(indexer_api_key="secret", qbittorrent_password="pw"), path)

    if os.name != "nt":
        assert stat.S_IMODE(config.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load(path).indexer_api_key == "secret"
    assert load(path).qbittorrent_password == "pw"


def test_save_never_writes_secrets_with_a_loose_mode(tmp_path, monkeypatch):
    path = tmp_path / "config" / "settings.json"
    seen: list[tuple[int, str]] = []
    real_replace = os.replace

    def spy_replace(source, destination):
        seen.append(
            (
                stat.S_IMODE(Path(source).stat().st_mode),
                Path(source).read_text(encoding="utf-8"),
            )
        )
        real_replace(source, destination)

    monkeypatch.setattr(settings_module.os, "replace", spy_replace)

    save(Settings(indexer_api_key="top-secret"), path)

    assert seen
    mode, content = seen[0]
    if os.name != "nt":
        assert mode == 0o600
    assert "top-secret" in content
    assert load(path).indexer_api_key == "top-secret"


def test_failed_save_keeps_the_previous_settings_and_removes_temp(
    tmp_path, monkeypatch
):
    config = tmp_path / "config"
    path = config / "settings.json"
    save(Settings(indexer_api_key="old-key"), path)
    original = path.read_text(encoding="utf-8")

    def fail_fsync(fd):
        raise OSError("disk full")

    monkeypatch.setattr(settings_module.os, "fsync", fail_fsync)

    with pytest.raises(OSError, match="disk full"):
        save(Settings(indexer_api_key="new-key"), path)

    assert path.read_text(encoding="utf-8") == original
    assert load(path).indexer_api_key == "old-key"
    assert list(config.glob(".settings.json.*.tmp")) == []


def test_wizard_save_settings_is_private_and_atomic(tmp_path, monkeypatch):
    wizard = _load_wizard()
    monkeypatch.setattr(wizard, "written", [])
    config = tmp_path / "config"
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(config))
    path = config / "settings.json"

    wizard.save_settings({"indexer_api_key": "secret", "quality": "hires"})

    assert json.loads(path.read_text())["indexer_api_key"] == "secret"
    if os.name != "nt":
        assert stat.S_IMODE(config.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert wizard.written == [str(path)]

    original = path.read_text()

    def fail_replace(source, destination):
        raise OSError("simulated crash")

    monkeypatch.setattr(wizard.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated crash"):
        wizard.save_settings({"indexer_api_key": "new"})

    assert path.read_text() == original
    assert list(config.glob(".settings.json.*.tmp")) == []
