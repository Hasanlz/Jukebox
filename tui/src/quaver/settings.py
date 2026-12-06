"""Persistent Quaver settings.

The TUI is a torrent front end now, so the settings hold *service* endpoints
(Torznab and qBittorrent) and local library preferences.  There are no Qobuz
credentials any more.  A settings file written by an older release still
loads: unknown keys (``email``, ``password``, ``token``, ``app_id``,
``app_secret``, ``remember``) are ignored, and missing new keys take their
defaults.

The file can contain an indexer API key and a qBittorrent password, so it is
written with mode ``0600``.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

DEFAULT_INDEXER_CATEGORIES = "3000,3010,3040"
DEFAULT_METADATA_PLATFORM = "deezer"
QUALITY_VALUES = ("cd", "hires96", "hires")
PLATFORM_VALUES = ("deezer", "qobuz", "tidal")


@dataclass(slots=True)
class Settings:
    # -- library -------------------------------------------------------
    download_dir: str = str(Path.home() / "Music" / "Qobuz")
    quality: str = "hires"  # cd | hires96 | hires
    dir_template: str = "{artist}/{album}"
    file_template: str = "{tracknumber} - {title}"
    lyrics: bool = True
    min_seeders: int = 1
    keep_torrents: bool = False
    allow_lossy: bool = False
    allow_better: bool = False

    # -- search --------------------------------------------------------
    metadata_platform: str = DEFAULT_METADATA_PLATFORM
    # Maximum tracks a URL preview keeps (and therefore queues) in one run.
    # Zero means no limit: the whole playlist or album is previewed.
    limit: int = 0

    # -- Torznab indexer ----------------------------------------------
    indexer_url: str = ""
    indexer_api_key: str = ""
    indexer_categories: str = DEFAULT_INDEXER_CATEGORIES
    indexer_timeout: float = 30.0

    # -- qBittorrent ---------------------------------------------------
    qbittorrent_url: str = ""
    qbittorrent_username: str = ""
    qbittorrent_password: str = ""
    qbittorrent_api_key: str = ""
    qbittorrent_category: str = ""
    qbittorrent_save_path: str = ""
    # Seconds without a completed piece before trying the next release.
    # Zero disables the stall check; the TUI/CLI turn zero into ``None``.
    qbittorrent_stall_timeout: float = 300.0
    # Hard wall-clock limit for one torrent.
    qbittorrent_completion_timeout: float = 3600.0


def _path() -> Path:
    return config_dir() / "settings.json"


def config_dir() -> Path:
    base = os.environ.get("QUAVER_CONFIG_DIR")
    return Path(base) if base else Path.home() / ".config" / "quaver"


def _migrate_legacy(target: Path) -> None:
    """Move pre-rename settings (~/.config/qobuz-tui) to the new location."""
    if os.environ.get("QUAVER_CONFIG_DIR"):
        return  # custom dir requested; leave legacy files alone
    legacy = Path.home() / ".config" / "qobuz-tui" / "settings.json"
    if legacy.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            legacy.replace(target)
            target.chmod(0o600)
            legacy.parent.rmdir()
        except OSError:
            pass


def _coerce(default: object, value: object) -> object | None:
    """Keep a stored value only when it fits the field's type.

    JSON booleans are instances of ``int``, so the numeric branch excludes
    them explicitly.  A value of the wrong type is ignored rather than
    crashing a launch.
    """
    if isinstance(default, bool):
        return value if isinstance(value, bool) else None
    if isinstance(default, int) and not isinstance(default, bool):
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if isinstance(default, float):
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        return None
    if isinstance(default, str):
        return value if isinstance(value, str) else None
    return value if isinstance(value, type(default)) else None


def load(path: Path | None = None) -> Settings:
    path = path or _path()
    if not path.exists():
        _migrate_legacy(path)
    if not path.exists():
        return Settings()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return Settings()
    if not isinstance(data, dict):
        return Settings()
    settings = Settings()
    for item in fields(settings):
        if item.name not in data:
            continue
        coerced = _coerce(getattr(settings, item.name), data[item.name])
        if coerced is not None:
            setattr(settings, item.name, coerced)
    if settings.quality not in QUALITY_VALUES:
        settings.quality = "hires"
    if settings.metadata_platform not in PLATFORM_VALUES:
        settings.metadata_platform = DEFAULT_METADATA_PLATFORM
    if settings.qbittorrent_stall_timeout < 0 or not math.isfinite(
        settings.qbittorrent_stall_timeout
    ):
        settings.qbittorrent_stall_timeout = 0.0
    if (
        settings.qbittorrent_completion_timeout <= 0
        or not math.isfinite(settings.qbittorrent_completion_timeout)
    ):
        settings.qbittorrent_completion_timeout = 3600.0
    return settings


def save(settings: Settings, path: Path | None = None) -> None:
    path = path or _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(settings), indent=2))
    try:
        path.chmod(0o600)
    except OSError:
        pass


def indexer_categories(settings: Settings) -> tuple[str, ...]:
    """Parse the comma-separated category field, falling back to the default."""
    parts = tuple(
        part.strip() for part in settings.indexer_categories.split(",") if part.strip()
    )
    if not parts:
        return tuple(
            part.strip()
            for part in DEFAULT_INDEXER_CATEGORIES.split(",")
            if part.strip()
        )
    return parts
