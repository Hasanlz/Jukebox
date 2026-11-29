"""Metadata-only Qobuz adapter.

The package exposes the public catalogue reader used by URL intake.  No
login, subscription, stream or account credential lives here.
"""

from qobuz_downloader.qobuz._metadata import (
    QobuzMetadata,
    QobuzMetadataError,
)

__all__ = ["QobuzMetadata", "QobuzMetadataError"]
