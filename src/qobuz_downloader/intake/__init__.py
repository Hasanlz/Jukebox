"""URL intake: route four platform URLs to metadata-only adapters.

The public surface is small:

* :func:`route` turns one URL into ``(platform, kind, native_id)``,
* :func:`collect` resolves one or many URLs into :class:`IntakeResult`,
* :class:`MetadataPlatform` is the adapter contract, and
* :class:`PlatformRegistry` / :func:`register` hold the active adapters.

Short/share links are resolved only between known platform hosts.  Nothing
here reads audio, logs in, or asks for a subscription.
"""

from qobuz_downloader.intake._fake import FakePlatform
from qobuz_downloader.intake._model import (
    METADATA_ERROR,
    AlbumTracks,
    IntakeFailure,
    IntakeItem,
    IntakeResult,
)
from qobuz_downloader.intake._occurrences import occurrences_for
from qobuz_downloader.intake._protocol import MetadataPlatform
from qobuz_downloader.intake._registry import (
    REGISTRY,
    PlatformRegistry,
    register,
    registered,
    unregister,
)
from qobuz_downloader.intake._router import collect
from qobuz_downloader.intake._urls import (
    Route,
    is_short_url,
    parse_url,
    platform_for_host,
    resolve_short_url,
    route,
)

__all__ = [
    "AlbumTracks",
    "FakePlatform",
    "IntakeFailure",
    "IntakeItem",
    "IntakeResult",
    "METADATA_ERROR",
    "MetadataPlatform",
    "PlatformRegistry",
    "REGISTRY",
    "Route",
    "collect",
    "is_short_url",
    "occurrences_for",
    "parse_url",
    "platform_for_host",
    "register",
    "registered",
    "resolve_short_url",
    "route",
    "unregister",
]
