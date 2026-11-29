"""Torrent acquisition backend.

Only qBittorrent is implemented today.  The rest of the downloader imports
``TorrentClient`` and the value objects from here, never the concrete client,
so tests and a future Transmission backend can substitute their own.
"""

from qobuz_downloader.torrent._qbittorrent import (
    AuthenticationError,
    QBittorrentClient,
    QBittorrentConfig,
    QBittorrentError,
    TorrentClient,
    TorrentComplete,
    TorrentFailure,
    TorrentFailureReason,
    TorrentFile,
    TorrentHandle,
    TorrentOutcome,
    TorrentSource,
    TorrentSourceKind,
    TorrentState,
    TorrentStatus,
    info_hash_from_magnet,
    info_hash_from_torrent,
    map_torrent_state,
    normalize_info_hash,
)

__all__ = [
    "AuthenticationError",
    "QBittorrentClient",
    "QBittorrentConfig",
    "QBittorrentError",
    "TorrentClient",
    "TorrentComplete",
    "TorrentFailure",
    "TorrentFailureReason",
    "TorrentFile",
    "TorrentHandle",
    "TorrentOutcome",
    "TorrentSource",
    "TorrentSourceKind",
    "TorrentState",
    "TorrentStatus",
    "info_hash_from_magnet",
    "info_hash_from_torrent",
    "map_torrent_state",
    "normalize_info_hash",
]
