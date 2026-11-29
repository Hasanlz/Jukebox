"""Deezer clients.

There are two independent paths:

* :class:`DeezerMetadata` reads public ``api.deezer.com`` metadata for the
  torrent intake.  Importing it loads no encryption or streaming code.
* :class:`LiveDeezer` is the authenticated streaming client kept for the
  existing CLI/TUI until ticket 15 retires it.

Both names resolve lazily so a metadata-only caller never imports the
decryption module as a side effect.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - for type checkers only
    from qobuz_downloader.deezer._interface import Deezer
    from qobuz_downloader.deezer._metadata import (
        DeezerMetadata,
        DeezerMetadataError,
    )
    from qobuz_downloader.deezer.live import LiveDeezer

__all__ = ["Deezer", "DeezerMetadata", "DeezerMetadataError", "LiveDeezer"]


def __getattr__(name: str):
    if name == "Deezer":
        from qobuz_downloader.deezer._interface import Deezer

        return Deezer
    if name in {"DeezerMetadata", "DeezerMetadataError"}:
        from qobuz_downloader.deezer import _metadata

        return getattr(_metadata, name)
    if name == "LiveDeezer":
        from qobuz_downloader.deezer.live import LiveDeezer

        return LiveDeezer
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
