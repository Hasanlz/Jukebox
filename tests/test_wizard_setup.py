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


# -- issue 70: wizard links jukebox + quaver and offers optional extras ------


def test_stage_global_command_links_both_commands(wizard, monkeypatch, tmp_path):
    venv = tmp_path / "venv"
    bin_dir = venv / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("quaver", "jukebox"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(wizard.Path, "home", staticmethod(lambda: home))
    monkeypatch.setenv("PATH", str(home / ".local" / "bin") + ":/usr/bin:/bin")
    wizard.stage_global_command(venv)
    for name in ("quaver", "jukebox"):
        link = home / ".local" / "bin" / name
        assert link.is_symlink()
        assert link.resolve() == (bin_dir / name).resolve()


def test_stage_install_offers_optional_extras(wizard, monkeypatch, tmp_path):
    venv = tmp_path / "venv"
    python = venv / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("")
    monkeypatch.setattr(wizard, "venv_python", lambda v: python)
    monkeypatch.setattr(wizard, "confirm", lambda text: True)
    prompts = []

    def fake_ask_bool(text, default=False):
        prompts.append((text, default))
        return "archives" in text

    monkeypatch.setattr(wizard, "ask_bool", fake_ask_bool)
    commands = []
    monkeypatch.setattr(wizard, "run", lambda cmd, cwd=None: commands.append(cmd) or 0)
    assert wizard.stage_install(venv) is True
    assert any("archives" in text for text, _ in prompts)
    assert any("big-playlists" in text for text, _ in prompts)
    assert all(default is False for _, default in prompts)
    assert any("[archives]" in " ".join(map(str, cmd)) for cmd in commands)
    assert not any("[big-playlists]" in " ".join(map(str, cmd)) for cmd in commands)


def test_summary_mentions_jukebox_and_optional_extras(wizard, monkeypatch, tmp_path, capsys):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    settings = {
        "download_dir": str(tmp_path / "music"),
    }
    monkeypatch.setattr(wizard, "settings_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr(wizard, "clear", lambda: None)
    wizard.summary(settings, venv)
    output = capsys.readouterr().out
    assert "jukebox" in output
    assert "big-playlists" in output


# -- issue 65: Windows bootstrap parser and single-candidate handling --------


def test_bootstrap_ps1_has_valid_candidate_list_and_overwrite_guard():
    text = (ROOT / "bootstrap.ps1").read_text()
    assert "@('python',)" not in text
    assert "if ($cand.Count -gt 1)" in text
    assert "$cand[1..($cand.Length - 1)]" not in text
    assert text.count("exists but is not a git checkout") >= 2
    assert "Remove-Item $Dest -Recurse -Force" not in text


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh is not installed")
def test_bootstrap_ps1_parses_in_powershell():
    command = (
        "$errs = $null; "
        "[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{ROOT / 'bootstrap.ps1'}', [ref]$null, [ref]$errs) | Out-Null; "
        "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_ }; exit 1 }"
    )
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
