"""Turn Torznab results into parsed releases once, for every TUI consumer.

The Torznab client returns the canonical fields it can see from the XML; the
release-name parser is what supplies quality, bit depth, sample rate and the
artist/album split the matcher needs.  Wrapping the indexer here means the
dry-run preview and the acquisition runner always see the same values.
"""

from __future__ import annotations

from dataclasses import replace

from qobuz_downloader.domain import Release
from qobuz_downloader.torrent import parse_release


class ParsedIndexer:
    def __init__(self, indexer) -> None:
        self._indexer = indexer

    def __getattr__(self, name: str):
        return getattr(self._indexer, name)

    def search(self, query: str, *args, **kwargs) -> list[Release]:
        return [
            with_parsed(release)
            for release in self._indexer.search(query, *args, **kwargs)
        ]


def with_parsed(release: Release) -> Release:
    parsed = release.parsed or {}
    if release.quality is not None and parsed.get("format"):
        return release
    fields = parse_release(release.title, release)
    merged = {**parsed, **fields.as_dict()}
    return replace(
        release,
        quality=release.quality if release.quality is not None else fields.quality,
        parsed=merged,
    )
