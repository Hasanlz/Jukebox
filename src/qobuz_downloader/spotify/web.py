"""Client-credentials Web adapter (import-compatible public module)."""

from qobuz_downloader.spotify._web import SpotifyWeb

Spotify = SpotifyWeb

__all__ = ["Spotify", "SpotifyWeb"]
