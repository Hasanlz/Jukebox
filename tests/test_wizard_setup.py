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


# -- issue 64: --check propagates its exit status ---------------------------


def test_wizard_check_exits_nonzero_when_health_check_fails(tmp_path):
    script = tmp_path / "wizard.py"
    shutil.copy2(ROOT / "wizard.py", script)
    env = {"HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "no venv" in result.stdout


# -- issue 67: live connection test uses torznab_from_url + proxy fix --------


def test_connection_snippet_supports_multi_endpoint_and_proxy_normalization(
    wizard, monkeypatch, capsys
):
    import jukebox.torrent as torrent
    import quaver.net as quaver_net

    calls = {}

    class FakeIndexer:
        def caps(self):
            calls["caps"] = True

        def close(self):
            calls["closed"] = True

    def fake_torznab(url, key, **kwargs):
        calls["url"] = url
        calls["key"] = key
        calls["kwargs"] = kwargs
        return FakeIndexer()

    class FakeClient:
        def __init__(self, config):
            calls["config"] = config

        def version(self):
            return "5.0"

        def close(self):
            calls["client_closed"] = True

    def fake_proxy():
        calls["proxy"] = True

    monkeypatch.setattr(torrent, "torznab_from_url", fake_torznab)
    monkeypatch.setattr(torrent, "QBittorrentClient", FakeClient)
    monkeypatch.setattr(quaver_net, "normalize_proxy_env", fake_proxy)
    settings = {
        "indexer_url": "http://127.0.0.1:9001/api\nhttp://127.0.0.1:9002/api",
        "indexer_api_key": "KEY",
        "indexer_categories": "3000,3010",
        "indexer_timeout": 30,
        "qbittorrent_url": "http://127.0.0.1:8080",
        "qbittorrent_username": "user",
        "qbittorrent_password": "pass",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(settings)))
    exec(compile(wizard._connection_snippet(), "<snippet>", "exec"), {"__name__": "__main__"})
    assert calls["proxy"] is True
    assert calls["url"] == settings["indexer_url"]
    assert calls["key"] == "KEY"
    assert calls["kwargs"]["categories"] == ("3000", "3010")
    assert calls["caps"] and calls["closed"] and calls["client_closed"]
    output = capsys.readouterr().out
    assert "INDEXER OK" in output
    assert "QBITTORRENT OK" in output


# -- issue 68: rerunning the wizard keeps limit/timeouts --------------------


def test_load_settings_preserves_limit_and_qbittorrent_timeouts(wizard, monkeypatch, tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text(
        json.dumps(
            {
                "download_dir": "/music",
                "limit": 25,
                "qbittorrent_stall_timeout": 60.0,
                "qbittorrent_completion_timeout": 1200.0,
            }
        )
    )
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(config))
    settings = wizard.load_settings()
    assert settings["limit"] == 25
    assert settings["qbittorrent_stall_timeout"] == 60.0
    assert settings["qbittorrent_completion_timeout"] == 1200.0


# -- issue 69: yes/no prompts accept yes and no ------------------------------


def test_stage_preferences_parses_yes_and_no(wizard, monkeypatch):
    answers = {
        "library": "/music",
        "quality (cd": "cd",
        "lyrics": "no",
        "MP3": "yes",
        "above": "no",
    }

    def fake_read(prompt=""):
        for key, value in answers.items():
            if key in prompt:
                return value
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(wizard, "_read", fake_read)
    settings = {
        "download_dir": "/old",
        "quality": "hires",
        "lyrics": True,
        "allow_lossy": False,
        "allow_better": True,
    }
    result = wizard.stage_preferences(settings)
    assert result["lyrics"] is False
    assert result["allow_lossy"] is True
    assert result["allow_better"] is False


def test_ask_bool_reprompts_on_unrecognized_answer(wizard, monkeypatch):
    replies = iter(["maybe", "yes"])
    monkeypatch.setattr(wizard, "_read", lambda prompt="": next(replies))
    assert wizard.ask_bool("ok?", default=False) is True
    assert wizard._parse_bool("TRUE", False) is True
    assert wizard._parse_bool("no", True) is False


