"""URL intake: route four platform URLs to metadata-only adapters.

The public surface is small:

* :func:`route` turns one URL into ``(platform, kind, native_id)``,
* :func:`collect` resolves one or many URLs into :class:`IntakeResult`,
* :class:`MetadataPlatform` is the adapter contract, and
* :class:`PlatformRegistry` / :func:`register` hold the active adapters.

Short/share links are resolved only between known platform hosts.  Nothing
here reads audio, logs in, or asks for a subscription.
"""

from jukebox.intake._fake import FakePlatform
from jukebox.intake._model import (
    METADATA_ERROR,
    AlbumTracks,
    IntakeFailure,
    IntakeItem,
    IntakeResult,
)
from jukebox.intake._occurrences import occurrences_for
from jukebox.intake._protocol import MetadataPlatform
from jukebox.intake._registry import (
    REGISTRY,
    PlatformRegistry,
    register,
    registered,
    unregister,
)
from jukebox.intake._router import collect
from jukebox.intake._urls import (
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
