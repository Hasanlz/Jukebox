"""Spotify as a metadata platform: track, album, artist and playlist.

Both adapters implement :class:`qobuz_downloader.intake.MetadataPlatform`.
The public embed adapter needs no account; the Web adapter uses optional
application credentials and is never a requirement.  There is deliberately no
``stream`` or ``qualities`` entry point: Spotify supplies metadata only.
"""

from qobuz_downloader.spotify._embed import EmbedSpotify
from qobuz_downloader.spotify._errors import (
    SpotifyCredentialsError,
    SpotifyHTTPError,
)
from qobuz_downloader.spotify._factory import (
    CLIENT_ID_ENV,
    CLIENT_SECRET_ENV,
    build_spotify,
    create_spotify,
    default_spotify,
    factory,
    from_env,
    make_spotify,
    spotify_adapter,
    spotify_from_env,
)
from qobuz_downloader.spotify._web import SpotifyWeb
from qobuz_downloader.spotify.urls import parse_spotify

# ``Spotify`` was the old matcher-only client's name; keeping the alias lets
# callers migrate without an import fork.
Spotify = SpotifyWeb
SpotifyAdapter = SpotifyWeb

__all__ = [
    "CLIENT_ID_ENV",
    "CLIENT_SECRET_ENV",
    "EmbedSpotify",
    "Spotify",
    "SpotifyAdapter",
    "SpotifyCredentialsError",
    "SpotifyHTTPError",
    "SpotifyWeb",
    "build_spotify",
    "create_spotify",
    "default_spotify",
    "factory",
    "from_env",
    "make_spotify",
    "parse_spotify",
    "spotify_adapter",
    "spotify_from_env",
]
