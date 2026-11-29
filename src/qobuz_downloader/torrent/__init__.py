"""Torrent acquisition backend: Torznab, releases, qBittorrent and import.

The rest of the downloader imports the protocols and value objects from
here, never the concrete clients, so tests and a future Transmission
backend can substitute their own.
"""

from qobuz_downloader.torrent._indexer import (
    DEFAULT_CATEGORIES,
    IndexerError,
    LiveTorznab,
    TorznabIndexer,
    parse_torznab,
    redact,
)
from qobuz_downloader.torrent._import import (
    ImportOptions,
    ImportReport,
    ImportStatus,
    Importer,
    LibraryImporter,
    TrackImport,
    classify_flac,
    classify_mp3,
)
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
    "DEFAULT_CATEGORIES",
    "ImportOptions",
    "ImportReport",
    "ImportStatus",
    "Importer",
    "IndexerError",
    "LibraryImporter",
    "LiveTorznab",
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
    "TorznabIndexer",
    "TrackImport",
    "classify_flac",
    "classify_mp3",
    "info_hash_from_magnet",
    "info_hash_from_torrent",
    "map_torrent_state",
    "normalize_info_hash",
    "parse_torznab",
    "redact",
]
