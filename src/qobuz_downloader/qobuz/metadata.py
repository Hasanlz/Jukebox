"""Public import path for the metadata-only Qobuz adapter.

The implementation lives in :mod:`qobuz_downloader.qobuz._metadata`; this
module exists so callers can use the obvious name without reaching into a
private module.
"""

from qobuz_downloader.qobuz._metadata import (
    QobuzMetadata,
    QobuzMetadataError,
)

__all__ = ["QobuzMetadata", "QobuzMetadataError"]
