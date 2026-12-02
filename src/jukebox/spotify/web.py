"""Client-credentials Web adapter (import-compatible public module)."""

from jukebox.spotify._web import SpotifyWeb

Spotify = SpotifyWeb

__all__ = ["Spotify", "SpotifyWeb"]
