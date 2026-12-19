#!/usr/bin/env python3
"""Quaver setup wizard — cross-platform installer for jukebox + TUI.

Run from anywhere inside a checkout:

    python wizard.py            (Windows)
    python3 wizard.py           (macOS / Linux)

Flags:
    --defaults     accept defaults for every prompt (keeps saved values)
    --check        health-check an existing setup; change nothing
    --skip-install skip venv/pip stages (use with --check or a ready venv)
    --no-test      skip the live connection test

Walks the human through the stages only a person can do (qBittorrent Web UI
and Torznab endpoint values), runs the mechanical stages (venv, pip, global
command), writes the app's own settings file, and ends with real connection
tests against qBittorrent and the indexer.  There is no Qobuz account step:
the metadata platforms need no login.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
MIN_PYTHON = (3, 12)

if sys.stdout.isatty() and os.name != "nt":
    BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
    BLUE, GREEN, YELLOW, RED = "\033[34m", "\033[32m", "\033[33m", "\033[31m"
else:
    BOLD = DIM = RESET = BLUE = GREEN = YELLOW = RED = ""

TOTAL_STAGES = 7
_stage_index = 0
skipped: list[str] = []
written: list[str] = []


# ── wizard library ─────────────────────────────────────────────────────────


def _tty():
    """Reading terminal, even when stdin is a pipe (curl | bash)."""
    if sys.stdin.isatty():
        return sys.stdin
    if os.name != "nt":
        try:
            return open("/dev/tty", "r")
        except OSError:
            pass
    return sys.stdin


def _read(prompt: str = "") -> str | None:
    handle = _tty()
    try:
        if prompt:
            print(prompt, end="", flush=True)
        line = handle.readline()
    except OSError:
        return None
    if line == "":
        return None
    return line.rstrip("\n")


def clear() -> None:
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def say(text: str = "") -> None:
    print(f"  {text}")


def step(text: str) -> None:
    print(f"  {BLUE}•{RESET} {text}")


def note(text: str) -> None:
    print(f"  {DIM}{text}{RESET}")


def good(text: str) -> None:
    print(f"  {GREEN}✓{RESET} {text}")


def warn(text: str) -> None:
    print(f"  {YELLOW}⚠ {text}{RESET}")


def fail(text: str) -> None:
    print(f"  {RED}✗ {text}{RESET}")


def banner(title: str) -> None:
    clear()
    print(f"\n{BOLD}{BLUE}  {title}{RESET}")
    print(f"  {DIM}{TOTAL_STAGES} stages{RESET}\n")
    print(f"  {DIM}This wizard asks for the few service values only you can provide.")
    print("  Stop with Ctrl-C any time; it remembers saved values.")
    print(f"{RESET}")
    pause("Ready to start?")


def stage(name: str) -> None:
    global _stage_index
    _stage_index += 1
    clear()
    print(f"\n{BOLD}{BLUE}▸ Stage {_stage_index}/{TOTAL_STAGES} · {name}{RESET}\n")


def pause(text: str = "Press Enter to continue") -> None:
    if DEFAULTS:
        return
    answer = _read(f"  {DIM}{text}{RESET} ")
    if answer is None:
        cancel()


def _parse_bool(reply: str, default: bool) -> bool | None:
    value = reply.strip().lower()
    if not value:
        return default
    if value in ("y", "yes", "true"):
        return True
    if value in ("n", "no", "false"):
        return False
    return None


def ask_bool(text: str, default: bool = False) -> bool:
    """Ask a yes/no question accepting y/yes/true and n/no/false."""
    if DEFAULTS:
        return default
    marker = "Y/n" if default else "y/N"
    while True:
        reply = _read(f"  {YELLOW}? {text} [{marker}]{RESET} ")
        if reply is None:
            cancel()
        parsed = _parse_bool(reply, default)
        if parsed is not None:
            return parsed
        warn("please answer yes or no")


def confirm(text: str) -> bool:
    return ask_bool(text, default=False)


def ask(prompt: str, default: str = "") -> str:
    if DEFAULTS:
        return default
    suffix = f" {DIM}[Enter = {default}]{RESET}" if default else ""
    reply = _read(f"  {BOLD}{prompt}{RESET}{suffix} ")
    if reply is None:
        cancel()
    return reply.strip() or default


def ask_secret(prompt: str) -> str:
    if DEFAULTS:
        return ""
    try:
        return getpass.getpass(f"  {BOLD}{prompt}{RESET} ").strip()
    except (EOFError, OSError):
        cancel()


def ask_secret_or_keep(prompt: str, current: str) -> str:
    """Ask for a secret, but keep the stored one when nothing is typed."""
    value = ask_secret(prompt)
    return value or current


def cancel() -> None:
    print(f"\n  {RED}cancelled — re-run the wizard any time{RESET}\n")
    raise SystemExit(130)


def run(cmd: list[str], cwd: Path | None = None) -> int:
    note("$ " + " ".join(str(c) for c in cmd))
    try:
        return subprocess.run([str(c) for c in cmd], cwd=cwd).returncode
    except OSError as error:
        fail(str(error))
        return 1


# ── settings (same file the app reads) ─────────────────────────────────────


def settings_path() -> Path:
    base = os.environ.get("QUAVER_CONFIG_DIR")
    root = Path(base) if base else Path.home() / ".config" / "quaver"
    return root / "settings.json"


def load_settings() -> dict:
    path = settings_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    base = {
        "download_dir": str(Path.home() / "Music"),
        "quality": "hires",
        "dir_template": "{artist}/{album}",
        "file_template": "{tracknumber} - {title}",
        "lyrics": True,
        "min_seeders": 1,
        "keep_torrents": False,
        "allow_lossy": False,
        "allow_better": False,
        "metadata_platform": "deezer",
        "limit": 0,
        "indexer_url": "",
        "indexer_api_key": "",
        "indexer_categories": "3000,3010,3040",
        "indexer_timeout": 30.0,
        "qbittorrent_url": "",
        "qbittorrent_username": "",
        "qbittorrent_password": "",
        "qbittorrent_api_key": "",
        "qbittorrent_category": "",
        "qbittorrent_save_path": "",
        "qbittorrent_stall_timeout": 300.0,
        "qbittorrent_completion_timeout": 3600.0,
    }
    for key, value in data.items():
        if key in base:
            base[key] = value
    return base


def save_settings(settings: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(json.dumps(settings, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if os.name != "nt":
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            pass
        else:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                os.close(dir_fd)
    written.append(str(path))
    good(f"wrote settings → {path}")


# ── install plumbing ───────────────────────────────────────────────────────


def venv_dir() -> Path:
    return REPO_ROOT / ".venv"


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin") / (
        "python.exe" if os.name == "nt" else "python"
    )


def venv_script(venv: Path, name: str) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin") / (
        f"{name}.exe" if os.name == "nt" else name
    )


# ── flags ──────────────────────────────────────────────────────────────────

DEFAULTS = False
NO_TEST = False


def has_package(venv: Path, name: str) -> bool:
    probe = (
        "import importlib.util,sys;"
        f"sys.exit(0 if importlib.util.find_spec({name!r}) else 1)"
    )
    return run([venv_python(venv), "-c", probe]) == 0


# ── stages ─────────────────────────────────────────────────────────────────


def stage_system() -> None:
    stage("System check")
    say(f"Python {sys.version.split()[0]} · {os.name} · {sys.platform}")
    if sys.version_info < MIN_PYTHON:
        fail(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required "
             f"(found {sys.version_info.major}.{sys.version_info.minor}).")
        say("Install a newer Python, then re-run the wizard:")
        if os.name == "nt":
            step("winget install Python.Python.3.12")
        elif sys.platform == "darwin":
            step("brew install python@3.12")
        else:
            step("sudo apt install python3.12  (or your distro's equivalent)")
        raise SystemExit(1)
    good("Python version OK")
    say(f"Repository: {REPO_ROOT}")
    if not (REPO_ROOT / "pyproject.toml").exists() or not (REPO_ROOT / "tui").is_dir():
        fail("run the wizard from a clone of the jukebox repository (pyproject.toml + tui/ "
             "must be next to this script).")
        say("git clone https://github.com/Hasanlz/Jukebox && cd Jukebox && python wizard.py")
        raise SystemExit(1)
    good("repository layout OK")
    pause()


def stage_install(venv: Path) -> bool:
    stage("Virtual environment & packages")
    if venv_python(venv).exists():
        say(f"venv already exists at {venv}")
        if not confirm("reuse it"):
            if confirm("delete and recreate it"):
                shutil.rmtree(venv, ignore_errors=True)
            else:
                return False
    if not venv_python(venv).exists():
        step(f"creating venv → {venv}")
        if run([sys.executable, "-m", "venv", str(venv)]) != 0:
            fail("venv creation failed")
            return False
    if run([venv_python(venv), "-m", "pip", "install", "--upgrade", "pip"]) != 0:
        warn("pip upgrade failed (offline?); continuing")
    step("installing the downloader library")
    if run([venv_python(venv), "-m", "pip", "install", "-e", str(REPO_ROOT)]) != 0:
        fail("library install failed — check network / Python version")
        return False
    step("installing the terminal UI (quaver)")
    if run([venv_python(venv), "-m", "pip", "install", "-e", str(REPO_ROOT / "tui")]) != 0:
        fail("TUI install failed")
        return False
    good("quaver installed into the venv")
    for extra, description in (
        ("archives", "optional .rar/.7z extraction support"),
        ("big-playlists", "optional Spotify playlists longer than 100 tracks"),
    ):
        if ask_bool(f"install the {extra} extra ({description})?", default=False):
            step(f"installing the {extra} extra")
            if run([
                venv_python(venv), "-m", "pip", "install", "-e",
                f"{REPO_ROOT}[{extra}]",
            ]) != 0:
                warn(f"{extra} extra install failed (you can install it later)")
            else:
                good(f"{extra} extra installed")
        else:
            skipped.append(f"optional {extra} extra (pip install -e \".[{extra}]\" in the venv)")
    return True


def stage_indexer(settings: dict) -> dict:
    stage("Torznab indexer")
    say("The tool searches one Torznab endpoint. Prowlarr or Jackett serves it:")
    say("  Prowlarr → Indexers → a Torznab URL (or the app's own Torznab URL)")
    say("  Jackett  → the all-indexers Torznab URL")
    say("No torrent site is scraped directly.")
    if settings["indexer_url"]:
        good(f"remembered indexer: {settings['indexer_url']}")
    say("")
    settings["indexer_url"] = ask(
        "Torznab URL", settings["indexer_url"]
    )
    settings["indexer_api_key"] = ask_secret_or_keep(
        "Torznab API key (hidden, Enter keeps the saved one):",
        settings["indexer_api_key"],
    )
    settings["indexer_categories"] = ask(
        "categories (comma-separated)", settings["indexer_categories"]
    )
    return settings


def stage_qbittorrent(settings: dict) -> dict:
    stage("qBittorrent")
    say("qBittorrent 4.6+ must be running with its Web UI enabled.")
    say("Use a username + password, or an API key; both are stored locally.")
    if settings["qbittorrent_url"]:
        good(f"remembered qBittorrent: {settings['qbittorrent_url']}")
    say("")
    settings["qbittorrent_url"] = ask(
        "qBittorrent Web UI URL", settings["qbittorrent_url"]
    )
    settings["qbittorrent_username"] = ask(
        "username", settings["qbittorrent_username"]
    )
    settings["qbittorrent_password"] = ask_secret_or_keep(
        "password (hidden, Enter keeps the saved one):",
        settings["qbittorrent_password"],
    )
    settings["qbittorrent_api_key"] = ask_secret_or_keep(
        "API key (hidden, optional, Enter keeps the saved one):",
        settings["qbittorrent_api_key"],
    )
    settings["qbittorrent_category"] = ask(
        "category (optional)", settings["qbittorrent_category"]
    )
    settings["qbittorrent_save_path"] = ask(
        "torrent save path (optional)", settings["qbittorrent_save_path"]
    )
    return settings


def stage_preferences(settings: dict) -> dict:
    stage("Preferences")
    settings["download_dir"] = ask("library directory", settings["download_dir"])
    say("")
    say("quality ceiling — releases are chosen at the best tier up to this:")
    say("   cd = 16-bit/44.1 kHz · hires96 = 24-bit/96 kHz · hires = 24-bit/192 kHz")
    quality = ask("quality (cd/hires96/hires)", settings["quality"]).lower()
    settings["quality"] = quality if quality in ("cd", "hires96", "hires") else "hires"
    lyrics = ask_bool("save synced lyrics (.lrc) alongside files?",
                      default=settings["lyrics"])
    settings["lyrics"] = lyrics
    settings["allow_lossy"] = ask_bool(
        "allow MP3 when no lossless release exists?",
        default=settings["allow_lossy"],
    )
    settings["allow_better"] = ask_bool(
        "allow a release above the quality ceiling?",
        default=settings["allow_better"],
    )
    return settings


def stage_global_command(venv: Path) -> None:
    stage("Make `quaver` and `jukebox` run anywhere")
    commands = ("quaver", "jukebox")
    exes = {name: venv_script(venv, name) for name in commands}
    missing = [name for name, exe in exes.items() if not exe.exists()]
    if missing:
        warn("missing console script(s): " + ", ".join(missing)
             + " — install stage may have failed")
    for name, exe in exes.items():
        if not exe.exists():
            continue
        if os.name == "nt":
            good(f"installed {name}: {exe}")
        else:
            target = Path.home() / ".local" / "bin" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            target.symlink_to(exe)
            good(f"linked {name} → {target}")
    if os.name == "nt":
        say("")
        step("Run them with the full path, or activate the venv:")
        step("    " + str(venv) + "\\Scripts\\activate")
        for name in commands:
            step(f"    {name}")
        note("or add the Scripts folder to your PATH to use them anywhere:")
        note("    " + str(exes["quaver"].parent))
        if confirm("add this to your user PATH now"):
            if run(["powershell", "-NoProfile", "-Command",
                    "[Environment]::SetEnvironmentVariable("
                    f"'PATH', [Environment]::GetEnvironmentVariable('PATH','User') "
                    f"+ ';" + str(exes["quaver"].parent) + "', 'User')"]) == 0:
                good("added to user PATH — open a new terminal")
            else:
                skipped.append("PATH registration (set it manually as shown above)")
        return
    if not exes["quaver"].exists():
        return
    target = Path.home() / ".local" / "bin" / "quaver"
    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    if str(target.parent) not in path_dirs:
        warn(f"{target.parent} is not on PATH")
        rc = Path.home() / (".zshrc" if "zsh" in os.environ.get("SHELL", "")
                            else ".bashrc")
        if confirm(f"add export PATH to {rc.name} now"):
            with open(rc, "a") as handle:
                handle.write('\nexport PATH="$HOME/.local/bin:$PATH"\n')
            written.append(f"PATH export in {rc}")
            good("added — open a new shell (or `source " + str(rc) + "`)")
        else:
            skipped.append('PATH (add: export PATH="$HOME/.local/bin:$PATH")')
    else:
        good("~/.local/bin is on PATH — `quaver` and `jukebox` will just work")


def _connection_snippet() -> str:
    return textwrap.dedent(
        """
        import json, sys
        settings = json.load(sys.stdin)
        from quaver.net import normalize_proxy_env
        from jukebox.torrent import (
            QBittorrentClient,
            QBittorrentConfig,
            torznab_from_url,
        )

        normalize_proxy_env()
        categories = tuple(
            part.strip()
            for part in settings.get("indexer_categories", "").split(",")
            if part.strip()
        )
        indexer = torznab_from_url(
            settings["indexer_url"],
            settings.get("indexer_api_key", ""),
            categories=categories or ("3000", "3010", "3040"),
            timeout=float(settings.get("indexer_timeout") or 30),
        )
        try:
            indexer.caps()
            print("INDEXER OK")
        finally:
            indexer.close()

        client = QBittorrentClient(
            QBittorrentConfig(
                url=settings["qbittorrent_url"],
                username=settings.get("qbittorrent_username") or None,
                password=settings.get("qbittorrent_password") or None,
                api_key=settings.get("qbittorrent_api_key") or None,
                category=settings.get("qbittorrent_category") or None,
                save_path=settings.get("qbittorrent_save_path") or None,
            )
        )
        try:
            print("QBITTORRENT OK", client.version())
        finally:
            client.close()
        """
    )


def stage_test(settings: dict, venv: Path) -> None:
    stage("Test connections")
    if NO_TEST:
        skipped.append("live connection test (--no-test)")
        return
    missing: list[str] = []
    if not settings["indexer_url"] or not settings["indexer_api_key"]:
        missing.append("Torznab URL + API key")
    if not settings["qbittorrent_url"] or not (
        settings["qbittorrent_api_key"]
        or (settings["qbittorrent_username"] and settings["qbittorrent_password"])
    ):
        missing.append("qBittorrent URL + credentials")
    if missing:
        warn("not configured yet: " + ", ".join(missing))
        note("run `quaver` and use Settings (,) once the services are running")
        skipped.append("live connection test")
        return
    say("contacting the Torznab indexer and qBittorrent…")
    result = subprocess.run(
        [str(venv_python(venv)), "-c", _connection_snippet()],
        input=json.dumps(settings),
        capture_output=True,
        text=True,
    )
    output = (result.stdout + result.stderr).strip()
    lines = [line for line in output.splitlines() if line.strip()]
    if result.returncode == 0:
        for line in lines:
            good(line)
    else:
        fail("connection test failed")
        for line in lines[-6:]:
            note(line)
        note("check that both services are running and reachable, then re-run")
        skipped.append("live connection test")


def summary(settings: dict, venv: Path) -> None:
    clear()
    print(f"\n{BOLD}{GREEN}  ✓ Setup complete{RESET}\n")
    for item in written:
        note(f"wrote: {item}")
    qexe = venv_script(venv, "quaver")
    jexe = venv_script(venv, "jukebox")
    step(f"start the app:  {qexe if os.name == 'nt' else 'quaver'}")
    step(f"or use the CLI:  {jexe if os.name == 'nt' else 'jukebox'} URL --dir ~/Music")
    note(f"library: {settings['download_dir']}")
    note(f"settings: {settings_path()}")
    say("")
    extra = shutil.which("mpv") or shutil.which("ffplay")
    if extra:
        good("audio playback available (player bar works)")
    else:
        warn("no audio player found — playback needs ffplay or mpv:")
        if os.name == "nt":
            step("winget install Gyan.FFmpeg")
        elif sys.platform == "darwin":
            step("brew install ffmpeg   (or: brew install mpv)")
        else:
            step("sudo apt install ffmpeg   (or: sudo apt install mpv)")
    if not (shutil.which("unrar") or shutil.which("7z") or shutil.which("bsdtar")):
        note("archive note: install the `archives` extra and an extractor for")
        note(".rar/.7z releases (pip install -e \".[archives]\" + unrar or 7z)")
    note("playlist note: the `big-playlists` extra pages Spotify playlists over")
    note("100 tracks (pip install -e \".[big-playlists]\")")
    if skipped:
        print("")
        warn("still to do by hand:")
        for item in skipped:
            note(f"  - {item}")
    print("")


def health_check(venv: Path) -> int:
    print("quaver health check\n")
    problems = 0
    if sys.version_info < MIN_PYTHON:
        fail(f"python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ required"); problems += 1
    else:
        good(f"python {sys.version.split()[0]}")
    if venv_python(venv).exists():
        good(f"venv: {venv}")
        if has_package(venv, "quaver") and has_package(venv, "jukebox"):
            good("packages installed")
        else:
            fail("packages missing in venv — re-run wizard.py"); problems += 1
    else:
        fail(f"no venv at {venv} — run wizard.py"); problems += 1
    path = settings_path()
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            fail(f"unreadable settings: {path}"); problems += 1
        else:
            good(f"settings: {path}")
            if data.get("indexer_url") and data.get("indexer_api_key"):
                good("Torznab indexer configured")
            else:
                warn("Torznab indexer not configured — run wizard.py")
            if data.get("qbittorrent_url"):
                good("qBittorrent configured")
            else:
                warn("qBittorrent not configured — run wizard.py")
    else:
        warn(f"no settings file ({path})")
    return 1 if problems else 0


def main() -> int:
    global DEFAULTS, NO_TEST
    parser = argparse.ArgumentParser(prog="wizard.py",
                                     description="Quaver cross-platform setup wizard")
    parser.add_argument("--defaults", action="store_true",
                        help="accept defaults for every prompt")
    parser.add_argument("--check", action="store_true",
                        help="health-check an existing setup; change nothing")
    parser.add_argument("--skip-install", action="store_true")
    parser.add_argument("--no-test", action="store_true")
    args = parser.parse_args()
    DEFAULTS = args.defaults
    NO_TEST = args.no_test
    venv = venv_dir()
    if args.check:
        return health_check(venv)

    banner("Quaver setup — jukebox + terminal UI")
    stage_system()
    if args.skip_install:
        installed = venv_python(venv).exists()
        if not installed:
            warn("--skip-install set but no venv exists; later stages may fail")
    else:
        installed = stage_install(venv)
    if not installed:
        warn("install skipped/failed — continuing with setup anyway")
    settings = load_settings()
    settings = stage_indexer(settings)
    settings = stage_qbittorrent(settings)
    settings = stage_preferences(settings)
    save_settings(settings)
    if installed:
        stage_global_command(venv)
        stage_test(settings, venv)
    summary(settings, venv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
