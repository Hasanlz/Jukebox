"""Metadata-only Tidal adapter.

The package exposes the public partner-token reader used by URL intake.  No
device login, token cache or playback endpoint lives here.
"""

from qobuz_downloader.tidal.metadata import TidalMetadata

__all__ = ["TidalMetadata"]
