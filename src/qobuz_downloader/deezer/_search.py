"""Best-effort album metadata from Deezer's public search.

A few metadata platforms never expose the album a track belongs to: the
public Spotify embed returns playlist entries as a flat list of titles, and
an artist expansion can do the same.  Without an album the matcher may only
look for single-track releases, so the album packs that carry most lossless
music are never candidates.

This module fills *only* the missing album fields (album, album artist,
year) using the same public Deezer search the metadata adapter already
talks to: no ARL, no login, no media URLs.  It is deliberately best-effort:
a transport or parse failure leaves the track exactly as it was, and after
the first failure the whole run stops asking instead of waiting out one
timeout per track.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import httpx

from qobuz_downloader.domain import Track
from qobuz_downloader.queue._model import WantedOccurrence
from qobuz_downloader.text import clean_title, duration_score, normalize, similarity

log = logging.getLogger(__name__)

SEARCH_URL = "https://api.deezer.com/search"

#: A result must be the same song by the same performer, not a cover or a
#: karaoke version of it.
MIN_TITLE = 0.85
MIN_ARTIST = 0.7

#: Album names that are somebody else's recording of the song.
_NOT_ORIGINAL = (
    "karaoke",
    "tribute",
    "lullaby",
    "cover",
    "in the style of",
    "made famous",
    "piano version",
    "string quartet",
)


class DeezerAlbumLookup:
    """Resolve a track's album once, caching every answer."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        timeout: float = 8.0,
    ) -> None:
        self._client = client
        self._owns = client is None
        self._timeout = timeout
        self._cache: dict[tuple[str, str], tuple[str, str | None, int | None]] = {}
        self._disabled = False

    def close(self) -> None:
        if self._owns and self._client is not None:
            self._client.close()

    def album_for(self, track: Track) -> Track:
        if track.album or not track.artist or not track.title or self._disabled:
            return track
        key = (normalize(track.artist), normalize(track.title))
        if not key[0] or not key[1]:
            return track
        if key not in self._cache:
            self._cache[key] = self._search(track) or (None, None, None)
        album, album_artist, year = self._cache[key]
        if not album:
            return track
        return replace(
            track,
            album=album,
            album_artist=album_artist or track.album_artist,
            year=track.year if track.year is not None else year,
        )

    # -- internals -------------------------------------------------------
    def _client_or_none(self) -> httpx.Client | None:
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=True,
                headers={"User-Agent": "qobuz-downloader/0.1 (+metadata)"},
            )
        return self._client

    def _search(self, track: Track) -> tuple[str, str | None, int | None] | None:
        client = self._client_or_none()
        if client is None:
            return None
        query = f'artist:"{track.artist}" track:"{track.title}"'
        try:
            response = client.get(
                SEARCH_URL, params={"q": query, "limit": 25}
            )
        except httpx.HTTPError as error:
            # Most likely no network to Deezer: do not pay this timeout once
            # per track for the rest of the run.
            self._disabled = True
            log.debug("deezer album lookup disabled: %s", error)
            return None
        if response.status_code != 200:
            self._disabled = True
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return None

        best: tuple[float, dict[str, Any]] | None = None
        for row in rows:
            if not isinstance(row, dict):
                continue
            album = row.get("album")
            if not isinstance(album, dict) or not album.get("title"):
                continue
            title = str(album.get("title", ""))
            if any(marker in title.casefold() for marker in _NOT_ORIGINAL):
                continue
            title_score = similarity(
                clean_title(track.title), clean_title(row.get("title"))
            )
            artist = row.get("artist")
            artist_name = (
                str(artist.get("name"))
                if isinstance(artist, dict) and artist.get("name")
                else None
            )
            artist_score = _artist_score(track.artist, artist_name)
            if title_score < MIN_TITLE or artist_score < MIN_ARTIST:
                continue
            duration = row.get("duration")
            score = (
                title_score * 0.6
                + artist_score * 0.25
                + duration_score(track.duration_seconds, duration) * 0.15
            )
            if best is None or score > best[0]:
                best = (score, row)

        if best is None:
            return None
        row = best[1]
        album_title = str(row["album"]["title"]).strip()
        artist = row.get("artist")
        album_artist = (
            str(artist.get("name")).strip()
            if isinstance(artist, dict) and artist.get("name")
            else None
        )
        return album_title, album_artist, _release_year(row.get("album"))


def enrich_occurrences(
    occurrences: Sequence[WantedOccurrence],
    *,
    client: httpx.Client | None = None,
) -> list[WantedOccurrence]:
    """Fill missing album metadata on every occurrence, best-effort."""

    if not occurrences:
        return list(occurrences)
    lookup = DeezerAlbumLookup(client)
    try:
        enriched: list[WantedOccurrence] = []
        for occurrence in occurrences:
            track = lookup.album_for(occurrence.track)
            if track is occurrence.track:
                enriched.append(occurrence)
            else:
                enriched.append(replace(occurrence, track=track))
        return enriched
    finally:
        lookup.close()


def _artist_score(wanted: str, got: str | None) -> float:
    """Best similarity against any performer named in the credit.

    Platform credits can list several performers ("Miley Cyrus, Billy Idol")
    while Deezer names only the album artist.  Comparing the whole credit
    would reject an otherwise exact result.
    """

    if not got:
        return 0.0
    names = [
        part.strip()
        for part in re.split(r",| & | and | feat\.? | ft\.? ", wanted)
        if part.strip()
    ]
    best = similarity(wanted, got)
    for name in names:
        best = max(best, similarity(name, got))
    return best


def _release_year(album: Any) -> int | None:
    if not isinstance(album, dict):
        return None
    # Search rows usually omit the date; when present it is "YYYY-MM-DD".
    value = album.get("release_date")
    if isinstance(value, str) and len(value) >= 4 and value[:4].isdigit():
        return int(value[:4])
    return None
