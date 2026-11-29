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
from qobuz_downloader.torrent._match import (
    MATCH_THRESHOLD,
    CandidateCache,
    RankedRelease,
    Selection,
    choose,
    score_album,
    score_track,
    search_queries,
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
from qobuz_downloader.torrent._release import (
    ParsedRelease,
    classify_quality,
    parse_release,
)

__all__ = [
    "AuthenticationError",
    "CandidateCache",
    "DEFAULT_CATEGORIES",
    "IndexerError",
    "LiveTorznab",
    "MATCH_THRESHOLD",
    "ParsedRelease",
    "QBittorrentClient",
    "QBittorrentConfig",
    "QBittorrentError",
    "RankedRelease",
    "Selection",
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
    "choose",
    "classify_quality",
    "info_hash_from_magnet",
    "info_hash_from_torrent",
    "map_torrent_state",
    "normalize_info_hash",
    "parse_release",
    "parse_torznab",
    "redact",
    "score_album",
    "score_track",
    "search_queries",
]
