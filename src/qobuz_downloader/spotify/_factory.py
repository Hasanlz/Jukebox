"""Choose the best Spotify metadata backend for this run.

Client credentials are a pure enrichment: when both environment variables are
present the Web API is used (with the public embed path as its safety net),
otherwise the public embed adapter is used directly.  Nothing here ever asks
for a user login.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

import httpx

from qobuz_downloader.intake import MetadataPlatform
from qobuz_downloader.spotify._embed import EmbedSpotify
from qobuz_downloader.spotify._web import SpotifyWeb

CLIENT_ID_ENV = "SPOTIFY_CLIENT_ID"
CLIENT_SECRET_ENV = "SPOTIFY_CLIENT_SECRET"


def make_spotify(
    client_id: str | None = None,
    client_secret: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    http: httpx.Client | None = None,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] | None = None,
    attempts: int = 3,
    backoff: float = 0.5,
    max_workers: int = 4,
    fallback: bool = True,
) -> MetadataPlatform:
    """Build the Spotify adapter for the configured credentials.

    A partial or absent pair uses the public path.  A complete pair uses
    :class:`SpotifyWeb`; its own fallback means an expired/rejected token still
    resolves metadata through the embed pages rather than aborting the run.
    """
    source = os.environ if env is None else env
    identifier = (
        client_id if client_id is not None else source.get(CLIENT_ID_ENV, "")
    ).strip()
    secret = (
        client_secret
        if client_secret is not None
        else source.get(CLIENT_SECRET_ENV, "")
    ).strip()
    http = http or client
    public = EmbedSpotify(
        http=http,
        sleep=sleep,
        attempts=attempts,
        backoff=backoff,
        max_workers=max_workers,
    )
    if identifier and secret:
        return SpotifyWeb(
            identifier,
            secret,
            http=http,
            sleep=sleep,
            attempts=attempts,
            backoff=backoff,
            max_workers=max_workers,
            fallback=public if fallback else None,
        )
    return public


# Familiar spellings for callers that prefer a verb or a "from env" name.
build_spotify = make_spotify
create_spotify = make_spotify
spotify_from_env = make_spotify
from_env = make_spotify
spotify_adapter = make_spotify
default_spotify = make_spotify
factory = make_spotify

__all__ = [
    "CLIENT_ID_ENV",
    "CLIENT_SECRET_ENV",
    "build_spotify",
    "create_spotify",
    "default_spotify",
    "factory",
    "from_env",
    "make_spotify",
    "spotify_adapter",
    "spotify_from_env",
]
