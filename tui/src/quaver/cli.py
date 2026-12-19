"""Entry point for the quaver command."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__
from .net import normalize_proxy_env
from .settings import Settings, load as load_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quaver",
        description=(
            "Terminal UI for the torrent acquisition backend.  Configure the"
            " Torznab indexer and qBittorrent in the service settings screen."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"quaver {__version__}",
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=None,
        help="library directory (default: from settings)",
    )
    parser.add_argument("--db", default=None, help="queue database path")
    args = parser.parse_args(argv)
    normalize_proxy_env()
    settings: Settings = load_settings()
    if args.directory:
        settings.download_dir = str(Path(args.directory).expanduser())
    from .app import QuaverApp

    app = QuaverApp(
        settings=settings,
        db_path=Path(args.db) if args.db else None,
    )
    try:
        app.run()
    except KeyboardInterrupt:
        # Ctrl+C during startup/teardown: Textual restores the terminal itself;
        # exit quietly instead of spilling a traceback.
        return 130
    return 0
