"""Errors shared by the two Spotify metadata backends.

The distinction matters at one place only: client-credentials failures may
fall back to the public embed path, while a malformed or missing item is a
real metadata error.  Both remain ``RuntimeError`` so callers that already
treat adapter failures as ``metadata error`` keep working.
"""

from __future__ import annotations


class SpotifyHTTPError(RuntimeError):
    """A Spotify endpoint answered with an unusable status or payload."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.url = url


class SpotifyCredentialsError(SpotifyHTTPError):
    """The optional client-credentials flow is missing or no longer valid.

    It names both environment variables because the public embed pages cannot
    provide artist discographies; the CLI is expected to show this message.
    """

    def __init__(self, message: str | None = None, *, status: int | None = None) -> None:
        super().__init__(
            message
            or (
                "Spotify client credentials are required for this request;"
                " set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET"
            ),
            status=status,
        )
