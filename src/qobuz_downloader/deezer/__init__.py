"""Public-metadata Deezer adapter.

The package exposes the reader used by URL intake.  There is no ARL cookie,
gw-light session, media URL or Blowfish decryption here.
"""

from qobuz_downloader.deezer._metadata import (
    DeezerMetadata,
    DeezerMetadataError,
)

__all__ = ["DeezerMetadata", "DeezerMetadataError"]
