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

from jukebox.domain import Track
from jukebox.queue._model import WantedOccurrence
from jukebox.text import clean_title, duration_score, normalize, similarity

log = logging.getLogger(__name__)

SEARCH_URL = "https://api.deezer.com/search"

#: A result must be the same song by the same performer, not a cover or a
#: karaoke version of it.
MIN_TITLE = 0.85
MIN_ARTIST = 0.7

#: How many other albums to offer the matcher as pack sources.
_MAX_ALTERNATE_ALBUMS = 6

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

_LIVE_WORD = re.compile(r"(?i)\blive\b")


def _is_live_variant(wanted_title: str | None, row_title: object) -> bool:
    """True when a search row is a live take the request did not ask for.

    A live take by the same artist clears the title/artist/duration scores,
    so without this it becomes an "alternate album" and the matcher happily
    downloads it as though it were the studio recording ("Burning Bridges"
    vs "Burning Bridges (Live)" on a later live album).  A wanted title that
    itself says Live keeps its live rows.
    """

    if not row_title or not _LIVE_WORD.search(str(row_title)):
        return False
    return not _LIVE_WORD.search(wanted_title or "")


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
        self._cache: dict[
            tuple[str, str], tuple[str, str | None, int | None, tuple[str, ...]]
        ] = {}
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
            self._cache[key] = self._search(track) or (None, None, None, ())
        album, album_artist, year, alternates = self._cache[key]
        if not album:
            return track
        return replace(
            track,
            album=album,
            album_artist=album_artist or track.album_artist,
            year=track.year if track.year is not None else year,
            alternate_albums=alternates,
        )

    # -- internals -------------------------------------------------------
    def _client_or_none(self) -> httpx.Client | None:
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=True,
                headers={"User-Agent": "jukebox/0.3 (+metadata)"},
            )
        return self._client

    def _search(
        self, track: Track
    ) -> tuple[str, str | None, int | None, tuple[str, ...]] | None:
        # Deezer's fielded syntax silently returns zero rows for some
        # perfectly ordinary titles ("Haunted" by Evanescence, "St. John" by
        # We Are The Fallen).  A plain free-text query finds them, so the
        # fielded query is only the first attempt, not the only one.
        queries = (
            f'artist:"{track.artist}" track:"{track.title}"',
            f"{track.artist} {track.title}",
        )
        for query in queries:
            rows = self._rows(query)
            if rows is None:
                return None
            picked = self._pick(rows, track)
            if picked is not None:
                return picked
        return None

    def _rows(self, query: str) -> list[Any] | None:
        client = self._client_or_none()
        if client is None:
            return None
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
        return rows if isinstance(rows, list) else None

    def _pick(
        self, rows: list[Any], track: Track
    ) -> tuple[str, str | None, int | None, tuple[str, ...]] | None:
        scored: list[tuple[float, dict[str, Any], str, str | None]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            album = row.get("album")
            if not isinstance(album, dict) or not album.get("title"):
                continue
            album_title = str(album.get("title", "")).strip()
            if not album_title:
                continue
            if any(marker in album_title.casefold() for marker in _NOT_ORIGINAL):
                continue
            if _is_live_variant(track.title, row.get("title")):
                # A live take on a later album is not a pack source for the
                # studio recording, however well title and duration agree.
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
            scored.append((score, row, album_title, artist_name))

        if not scored:
            return None
        scored.sort(key=lambda entry: -entry[0])
        best_score, row, best_album, best_artist = scored[0]
        # Every other album that carries the same recording is a potential
        # pack source, best match first.  Bounded so a track with a dozen
        # compilations does not multiply the indexer queries without limit.
        alternates: list[str] = []
        seen = {normalize(best_album)}
        for _, _, album_title, _ in scored:
            folded = normalize(album_title)
            if folded in seen:
                continue
            seen.add(folded)
            alternates.append(album_title)
            if len(alternates) >= _MAX_ALTERNATE_ALBUMS:
                break
        return (
            best_album,
            best_artist,
            _release_year(row.get("album")),
            tuple(alternates),
        )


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
