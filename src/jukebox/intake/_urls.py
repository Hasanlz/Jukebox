"""Platform URL parsing and short-link resolution shared by every adapter.

The four platforms spell the same four item kinds differently: locale
prefixes, ``browse/`` segments, slugs after a numeric id, ``interpreter`` for
a Qobuz artist.  Parsing lives here so the router and the adapters agree on
one answer, and so short/share links can be resolved once before routing.

Short-link redirects are followed only while both ends are known platform
hosts.  A page that points at an arbitrary third-party URL is refused rather
than fetched.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import NamedTuple
from urllib.parse import urljoin, urlparse

import httpx

PLATFORMS = ("spotify", "qobuz", "deezer", "tidal")
KINDS = ("track", "album", "artist", "playlist")

# Canonical hosts.  ``www`` and the old ``play.spotify.com`` form are listed
# explicitly so host lookup stays a plain dictionary read.
_HOST_PLATFORMS: dict[str, str] = {
    "open.spotify.com": "spotify",
    "play.spotify.com": "spotify",
    "spotify.com": "spotify",
    "www.spotify.com": "spotify",
    "open.qobuz.com": "qobuz",
    "play.qobuz.com": "qobuz",
    "qobuz.com": "qobuz",
    "www.qobuz.com": "qobuz",
    "deezer.com": "deezer",
    "www.deezer.com": "deezer",
    "tidal.com": "tidal",
    "www.tidal.com": "tidal",
    "listen.tidal.com": "tidal",
}

_SHORT_HOST_PLATFORMS: dict[str, str] = {
    "spotify.link": "spotify",
    "spoti.fi": "spotify",
    "link.deezer.com": "deezer",
    "deezer.page.link": "deezer",
}

SHORT_HOSTS = frozenset(_SHORT_HOST_PLATFORMS)
KNOWN_HOSTS = frozenset(_HOST_PLATFORMS) | SHORT_HOSTS

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Qobuz and Deezer URLs put a human-readable slug between the kind and the
# id, so the first matching segment after the kind wins — never the last
# path segment blindly.
_SPOTIFY_ID = re.compile(r"[A-Za-z0-9]+")
_QOBUZ_ID = re.compile(r"\d+")
_QOBUZ_FALLBACK_ID = re.compile(r"[A-Za-z0-9]+")
_DEEZER_ID = re.compile(r"\d+")
_TIDAL_ID = re.compile(r"[A-Za-z0-9-]+")

_ALIASES = {
    "qobuz": {"interpreter": "artist"},
}


class Route(NamedTuple):
    """Where a URL points: platform, item kind and native identifier."""

    platform: str
    kind: str
    native_id: str


def platform_for_host(host: str | None) -> str | None:
    """The platform a host belongs to, or ``None`` for an unknown host."""
    if not host:
        return None
    host = host.lower().rstrip(".")
    return _HOST_PLATFORMS.get(host) or _SHORT_HOST_PLATFORMS.get(host)


def is_short_url(url: str) -> bool:
    """True when the URL is a known platform share/short link."""
    try:
        host = urlparse(url).hostname
    except ValueError:
        return False
    return (host or "").lower().rstrip(".") in SHORT_HOSTS


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError as error:
        raise ValueError(f"invalid URL: {url}") from error


def _segments(url: str) -> list[str]:
    return [segment for segment in urlparse(url).path.split("/") if segment]


def _find_kind(segments: list[str], platform: str) -> tuple[str, int]:
    aliases = _ALIASES.get(platform, {})
    for index, segment in enumerate(segments):
        lowered = segment.lower()
        if lowered in KINDS:
            return lowered, index
        alias = aliases.get(lowered)
        if alias is not None:
            return alias, index
    raise ValueError(f"unsupported {platform} URL: no item kind in path")


def _first_id(
    segments: list[str],
    start: int,
    pattern: re.Pattern[str],
) -> str:
    for segment in segments[start:]:
        if pattern.fullmatch(segment):
            return segment
    raise ValueError("URL is missing a native id")


def _qobuz_id(segments: list[str], start: int) -> str:
    """Qobuz ids are numeric or short alphanumeric tokens.

    A URL may put a human slug before the id
    (``.../album/some-title/0060254746222``) or append the id to a
    single-segment slug (``.../album/some-title-hd0b3sk0x1hub``).  Scan for
    a numeric segment first, then for an alphanumeric id, and only then
    split the last hyphenated token — never blindly take the last path
    segment.
    """
    after = segments[start:]
    for segment in after:
        if _QOBUZ_ID.fullmatch(segment):
            return segment
    for segment in after:
        if _QOBUZ_FALLBACK_ID.fullmatch(segment):
            return segment
    if after:
        tail = after[-1].rsplit("-", 1)[-1]
        if _QOBUZ_FALLBACK_ID.fullmatch(tail):
            return tail
    raise ValueError("URL is missing a native id")


def parse_url(url: str) -> Route:
    """Parse a canonical (already resolved) platform URL into a route."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"unsupported URL: {url}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in SHORT_HOSTS:
        raise ValueError(f"short URL has not been resolved: {url}")
    platform = platform_for_host(host)
    if platform is None:
        raise ValueError(f"unsupported URL host: {parsed.hostname or url}")

    segments = _segments(url)
    kind, index = _find_kind(segments, platform)
    after = index + 1
    if platform == "spotify":
        native_id = _first_id(segments, after, _SPOTIFY_ID)
    elif platform == "qobuz":
        native_id = _qobuz_id(segments, after)
    elif platform == "deezer":
        native_id = _first_id(segments, after, _DEEZER_ID)
    else:
        native_id = _first_id(segments, after, _TIDAL_ID)
    return Route(platform, kind, native_id)


def resolve_short_url(
    url: str,
    client: httpx.Client | None = None,
    *,
    max_hops: int = 5,
) -> str:
    """Follow a platform share link to its canonical URL.

    Every redirect target must be a known platform host.  An arbitrary URL
    supplied by the page (an open redirect, a tracking hop, a malicious
    short link) raises ``ValueError`` instead of being fetched.
    """
    if not is_short_url(url):
        return url

    owned = client is None
    client = client or httpx.Client(follow_redirects=False, timeout=10.0)
    current = url
    try:
        for _ in range(max_hops):
            host = _host(current)
            if host in SHORT_HOSTS:
                response = client.get(current, follow_redirects=False)
                location = response.headers.get("location")
                if (
                    response.status_code not in _REDIRECT_STATUSES
                    or not location
                ):
                    raise ValueError(f"short link did not redirect: {current}")
                target = urljoin(current, location)
                target_host = _host(target)
                if target_host not in KNOWN_HOSTS:
                    raise ValueError(
                        "short link redirected to untrusted host:"
                        f" {target_host or target}"
                    )
                current = target
                continue
            if platform_for_host(host) is not None:
                return current
            raise ValueError(f"refusing to follow redirect to unknown host: {host}")
        raise ValueError(f"too many redirects for short link: {url}")
    finally:
        if owned:
            client.close()


def route(
    url: str,
    client: httpx.Client | None = None,
    *,
    resolver: Callable[[str], str] | None = None,
) -> Route:
    """Resolve a URL to ``(platform, kind, native_id)``.

    Short links are resolved first.  ``resolver`` lets offline callers supply
    their own redirect map; otherwise ``client`` (or a short-lived default
    client) performs the redirect request.
    """
    if is_short_url(url):
        url = resolver(url) if resolver is not None else resolve_short_url(
            url, client=client
        )
    return parse_url(url)
