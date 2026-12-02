"""Public import path for the metadata-only Qobuz adapter.

The implementation lives in :mod:`jukebox.qobuz._metadata`; this
module exists so callers can use the obvious name without reaching into a
private module.
"""

from jukebox.qobuz._metadata import (
    QobuzMetadata,
    QobuzMetadataError,
)

__all__ = ["QobuzMetadata", "QobuzMetadataError"]
