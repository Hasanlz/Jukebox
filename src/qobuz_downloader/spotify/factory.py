"""Factory (import-compatible public module)."""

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
