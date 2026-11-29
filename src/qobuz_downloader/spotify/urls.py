"""Spotify URL parsing, delegating to the shared intake router."""

from __future__ import annotations

from qobuz_downloader.intake import parse_url


def parse_spotify(url: str) -> tuple[str, str]:
    """Return ``(kind, native_id)`` for a canonical Spotify URL."""
    target = parse_url(url)
    if target.platform != "spotify":
        raise ValueError(f"not a Spotify URL: {url}")
    return target.kind, target.native_id


__all__ = ["parse_spotify"]
