"""Torrent acquisition backend.

The release parser lives here because it is the only piece of the torrent
backend that can be tested as a pure function over a title.  The indexer,
matcher, qBittorrent client, planner and importer are added by later tickets.
"""

from qobuz_downloader.torrent._release import (
    ParsedRelease,
    classify_quality,
    parse_release,
)

__all__ = ["ParsedRelease", "classify_quality", "parse_release"]
