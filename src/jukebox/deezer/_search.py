"""Best-effort album metadata from Deezer's public search.

A few metadata platforms never expose the album a track belongs to: the
public Spotify embed returns playlist entries as a flat list of titles, and
an artist expansion can do the same.  Without an album the matcher may only
look for single-track releases, so the album packs that carry most lossless
music are never candidates.

This module fills the missing album metadata (album, album artist, year,
track number, disc number, cover) using the same public Deezer search and
album endpoints the metadata adapter already talks to: no ARL, no login, no
media URLs.  It is deliberately best-effort: a transport or parse failure
leaves the track exactly as it was, and after the first transport failure the
whole run stops asking instead of waiting out one timeout per track.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx

from jukebox.deezer._pagination import page_items
from jukebox.domain import Track
from jukebox.queue._model import WantedOccurrence
from jukebox.text import clean_title, duration_score, normalize, similarity

log = logging.getLogger(__name__)

_API = "https://api.deezer.com"
SEARCH_URL = f"{_API}/search"

#: Album fields the public search does not always carry; the album and track
#: endpoints fill them when needed.
_COVER_KEYS = ("cover_xl", "cover_big", "cover_medium", "cover", "cover_small")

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
_NOT_ORIGINAL_RE = re.compile(
    r"(?i)\b(?:"
    + "|".join(re.escape(marker) for marker in _NOT_ORIGINAL)
    + r")\b"
)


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


def needs_enrichment(track: Track) -> bool:
    """True when any album metadata field is still missing from ``track``."""

    return (
        not track.album
        or track.year is None
        or track.track_number is None
        or track.disc_number is None
        or not track.cover_url
    )


@dataclass(frozen=True, slots=True)
class _AlbumMatch:
    album: str
    album_artist: str | None
    album_id: str | None
    year: int | None
    alternates: tuple[str, ...]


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
        self._cache: dict[tuple[str, str], _AlbumMatch | None] = {}
        self._details: dict[str, tuple[int | None, str | None]] = {}
        self._track_lists: dict[str, list[dict[str, Any]]] = {}
        self._disabled = False

    def close(self) -> None:
        if self._owns and self._client is not None:
            self._client.close()

    def album_for(self, track: Track) -> Track:
        if (
            self._disabled
            or not track.artist
            or not track.title
            or not needs_enrichment(track)
        ):
            return track
        key = (normalize(track.artist), normalize(track.title))
        if not key[0] or not key[1]:
            return track
        if key not in self._cache:
            self._cache[key] = self._search(track)
        match = self._cache[key]
        if match is None:
            return track

        changes: dict[str, Any] = {}
        if not track.album:
            changes["album"] = match.album
        if not track.album_artist and match.album_artist:
            changes["album_artist"] = match.album_artist
        if not track.alternate_albums and match.alternates:
            changes["alternate_albums"] = match.alternates

        year = match.year
        cover: str | None = None
        if match.album_id and (track.year is None or not track.cover_url):
            album_year, cover = self._album_details(match.album_id)
            if year is None:
                year = album_year
        if track.year is None and year is not None:
            changes["year"] = year
        if not track.cover_url and cover:
            changes["cover_url"] = cover

        if match.album_id and (
            track.track_number is None or track.disc_number is None
        ):
            number, disc = self._track_numbers(match.album_id, track)
            if track.track_number is None and number is not None:
                changes["track_number"] = number
            if track.disc_number is None and disc is not None:
                changes["disc_number"] = disc

        if not changes:
            return track
        return replace(track, **changes)

    # -- internals -------------------------------------------------------
    def _client_or_none(self) -> httpx.Client | None:
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=True,
                headers={"User-Agent": "jukebox/0.3 (+metadata)"},
            )
        return self._client

    def _get_json(
        self, url: str, params: dict[str, Any] | None = None
    ) -> Any | None:
        if self._disabled:
            return None
        client = self._client_or_none()
        if client is None:
            return None
        try:
            response = client.get(url, params=params)
        except httpx.HTTPError as error:
            # Most likely no network to Deezer: do not pay this timeout once
            # per track for the rest of the run.
            self._disabled = True
            log.debug("deezer album lookup disabled: %s", error)
            return None
        if response.status_code != 200:
            # A specific album or request may be missing/forbidden/throttled;
            # that says nothing about the remaining tracks in this run.
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def _fetch_page(self, path: str, index: int) -> dict[str, Any]:
        payload = self._get_json(
            f"{_API}/{path}", params={"index": index} if index else None
        )
        return payload if isinstance(payload, dict) else {}

    def _album_details(self, album_id: str) -> tuple[int | None, str | None]:
        if album_id in self._details:
            return self._details[album_id]
        year: int | None = None
        cover: str | None = None
        payload = self._get_json(f"{_API}/album/{album_id}")
        if isinstance(payload, dict):
            year = _release_year(payload)
            cover = _cover_url(payload)
        self._details[album_id] = (year, cover)
        return year, cover

    def _album_track_rows(self, album_id: str) -> list[dict[str, Any]]:
        if album_id in self._track_lists:
            return self._track_lists[album_id]
        if self._disabled:
            rows: list[dict[str, Any]] = []
        else:
            rows = page_items(
                self._fetch_page, f"album/{album_id}/tracks"
            )
        self._track_lists[album_id] = rows
        return rows

    def _track_numbers(
        self, album_id: str, track: Track
    ) -> tuple[int | None, int | None]:
        best: tuple[float, dict[str, Any]] | None = None
        for row in self._album_track_rows(album_id):
            if not isinstance(row, dict):
                continue
            score = self._score_row(track, row)
            if score is None:
                continue
            if best is None or score > best[0]:
                best = (score, row)
        if best is None:
            return None, None
        row = best[1]
        number = _as_int(row.get("track_position"))
        if number is None:
            number = _as_int(row.get("position"))
        disc = _as_int(row.get("disk_number"))
        if disc is None:
            disc = _as_int(row.get("disc_number"))
        return number, disc

    def _search(self, track: Track) -> _AlbumMatch | None:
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
        payload = self._get_json(SEARCH_URL, params={"q": query, "limit": 25})
        if payload is None:
            return None
        rows = payload.get("data") if isinstance(payload, dict) else None
        return rows if isinstance(rows, list) else None

    def _score_row(self, track: Track, row: dict[str, Any]) -> float | None:
        row_title = row.get("title")
        if not isinstance(row_title, str) or not row_title.strip():
            return None
        if _is_live_variant(track.title, row_title):
            # A live take on a later album is not a pack source for the
            # studio recording, however well title and duration agree.
            return None
        title_score = similarity(clean_title(track.title), clean_title(row_title))
        artist_score = _artist_score(track.artist, _row_artist(row))
        if title_score < MIN_TITLE or artist_score < MIN_ARTIST:
            return None
        duration = row.get("duration")
        return (
            title_score * 0.6
            + artist_score * 0.25
            + duration_score(track.duration_seconds, duration) * 0.15
        )

    def _pick(self, rows: list[Any], track: Track) -> _AlbumMatch | None:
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
            if _NOT_ORIGINAL_RE.search(album_title):
                continue
            score = self._score_row(track, row)
            if score is None:
                continue
            scored.append((score, row, album_title, _row_artist(row)))

        if not scored:
            return None
        scored.sort(key=lambda entry: -entry[0])
        best = scored[0]
        if track.album:
            wanted_album = normalize(track.album)
            for entry in scored:
                if normalize(entry[2]) == wanted_album:
                    best = entry
                    break
        _, row, best_album, best_artist = best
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
        album = row.get("album")
        return _AlbumMatch(
            album=best_album,
            album_artist=best_artist,
            album_id=_album_id(album),
            year=_release_year(album),
            alternates=tuple(alternates),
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
                enriched.append(replace(occurrence, track=track).grouped())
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
    value = album.get("release_date")
    if isinstance(value, str) and len(value) >= 4 and value[:4].isdigit():
        return int(value[:4])
    return None


def _album_id(album: Any) -> str | None:
    if not isinstance(album, dict):
        return None
    value = album.get("id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _row_artist(row: dict[str, Any]) -> str | None:
    artist = row.get("artist")
    if isinstance(artist, dict):
        name = artist.get("name")
        return str(name) if name else None
    if isinstance(artist, str) and artist.strip():
        return artist.strip()
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _cover_url(payload: dict[str, Any]) -> str | None:
    for key in _COVER_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None
