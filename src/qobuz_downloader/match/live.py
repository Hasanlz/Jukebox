import logging
from dataclasses import replace

import httpx

from qobuz_downloader.domain import (
    Album,
    MatchResult,
    Matched,
    Track,
    Unmatched,
    UnmatchedTrack,
)
from qobuz_downloader.match._interface import Matcher
from qobuz_downloader.match._spotify import EmbedSpotify, SpotifyMetadata
from qobuz_downloader.match._spotify_urls import parse_spotify
from qobuz_downloader.qobuz import Qobuz
from qobuz_downloader.text import (
    clean_album as _clean_album,
    clean_title as _clean_title,
    duration_score as _duration_score,
    normalize as _normalize,
    similarity as _similarity,
)

log = logging.getLogger(__name__)

_THRESHOLD = 0.6

# A compilation cut carries no usable artist signal, so the album name and the
# running time carry the match instead. _COMPILATION_ALBUM is how closely the
# two album names must agree; _COMPILATION_CREDIT is the artist score such a
# match is worth — below a real performer credit, so it never outranks one.
_COMPILATION_ALBUM = 0.8
_COMPILATION_CREDIT = 0.75


def _is_compilation_cut(spotify: Track) -> bool:
    """True when the track is a compilation/soundtrack cut.

    A collection credits its tracks to itself, so the track's artist differs
    from the album's own artist. This is what makes an artist-name
    comparison unusable for the track, and the album name the reliable join.
    """
    album_artist = (spotify.album_artist or "").strip()
    if not album_artist:
        return False
    return _normalize(album_artist) != _normalize(spotify.artist)


def _score_track(spotify: Track, candidate: Track) -> float:
    title = _similarity(_clean_title(spotify.title), _clean_title(candidate.title))
    if title < 0.5:
        return 0.0
    artist = _similarity(spotify.artist, candidate.artist)
    duration = _duration_score(
        spotify.duration_seconds, candidate.duration_seconds
    )
    if artist < 0.5:
        # The artist names disagree. Usually that is the point — a shared
        # title alone is not a match, so "Ta Abad" by Az Shanbe must not queue
        # Mohsen Ebrahimzadeh's track of the same name. But on a compilation
        # the mismatch is bookkeeping, not identity: Spotify's
        # "Skylar Grey - Twisted" is Qobuz's "Various Artists - Twisted" on the
        # same album, at the same length. Accept that only when the track is a
        # compilation cut, the album names agree, and the lengths do too.
        if not (
            _is_compilation_cut(spotify)
            and _similarity(_clean_album(spotify.album), _clean_album(candidate.album))
            >= _COMPILATION_ALBUM
            and duration > 0.0
        ):
            return 0.0
        # A collection credit is weaker evidence than a performer credit, so
        # score it below one: where both exist the real credit wins.
        artist = _COMPILATION_CREDIT
    if title < 0.9 and duration == 0.0:
        # same artist, similar-looking title but a clearly different
        # recording: "Touching My Soul" vs "Touching Heaven" (a 40s+ gap)
        return 0.0
    return title * 0.6 + artist * 0.25 + duration * 0.15


def _spotify_track(payload: dict) -> Track:
    album = payload.get("album") or {}
    return Track(
        id=f"spotify:{payload['id']}",
        title=payload.get("name", ""),
        artist=payload.get("artists", [{}])[0].get("name", ""),
        album=album.get("name") or None,
        duration_seconds=payload.get("duration_ms", 0) // 1000,
        album_artist=(album.get("artists") or [{}])[0].get("name") or None,
    )


def source_name_of(track_id: str) -> str:
    """Source prefix of a (possibly qualified) track id, "" for bare ids."""
    source, _, _rest = track_id.rpartition(":")
    return source


class LiveSpotify(Matcher):
    def __init__(
        self,
        qobuz: Qobuz,
        client_id: str = "",
        client_secret: str = "",
        api: SpotifyMetadata | None = None,
        catalog=None,
    ) -> None:
        self._qobuz = qobuz
        self._api = api or EmbedSpotify()
        # Optional multi-source resolver (see match._catalog); when absent
        # matching stays Qobuz-only, which is today's default behavior.
        self._catalog = catalog
        self._sources_label = getattr(catalog, "label", "Qobuz")

    def match(self, url: str) -> MatchResult:
        kind, spotify_id = parse_spotify(url)
        if kind == "track":
            return self._match_track_url(spotify_id)
        if kind == "album":
            return self._match_album_url(spotify_id)
        return self._match_playlist(spotify_id)

    def _match_track_url(self, spotify_id: str) -> MatchResult:
        spotify_track = _spotify_track(self._api.track(spotify_id))
        candidate = self._best_track(spotify_track)
        if candidate is None:
            return Unmatched(
                url=spotify_id,
                reason=f"no {self._sources_label} match for {spotify_track.artist} - {spotify_track.title}",
            )
        return Matched([candidate])

    def _match_album_url(self, spotify_id: str) -> MatchResult:
        payload = self._api.album(spotify_id)
        spotify_album = Album(
            id=f"spotify:{payload['id']}",
            title=payload.get("name", ""),
            artist=payload.get("artists", [{}])[0].get("name", ""),
            tracks_count=payload.get("total_tracks"),
        )
        candidate = self._best_album(spotify_album)
        if candidate is None:
            return Unmatched(
                url=spotify_id,
                reason=f"no Qobuz match for album {spotify_album.artist} - {spotify_album.title}",
            )
        # the matched Qobuz album is the collection; its own track numbers apply
        tracks = self._qobuz.tracks(candidate)
        total = candidate.tracks_count or len(tracks)
        return Matched(
            [
                replace(track, collection=candidate.title, track_total=total)
                for track in tracks
            ]
        )

    def _match_playlist(self, spotify_id: str) -> MatchResult:
        matched: list[Track] = []
        unmatched: list[UnmatchedTrack] = []
        name = self._api.playlist_name(spotify_id)
        log.info("matching playlist %s (%s) against Qobuz", spotify_id, name or "unnamed")
        payloads = self._api.playlist_tracks(spotify_id)
        total = len(payloads)
        for position, payload in enumerate(payloads, start=1):
            spotify_track = _spotify_track(payload)
            log.info("[%d] %s - %s", position, spotify_track.artist, spotify_track.title)
            try:
                candidate = self._best_track(spotify_track)
            except (httpx.HTTPError, RuntimeError) as error:
                # A failing search for one track (Qobuz's backend 400s/hangs
                # on some queries) must not abandon the rest of the playlist:
                # report this track unmatched and keep queuing the others.
                log.warning("    search error, treated as unmatched: %s", error)
                unmatched.append(
                    UnmatchedTrack(
                        title=spotify_track.title,
                        artist=spotify_track.artist,
                        reason=f"search error: {error}",
                    )
                )
                continue
            if candidate is None:
                log.warning("    no %s match", self._sources_label)
                unmatched.append(
                    UnmatchedTrack(
                        title=spotify_track.title,
                        artist=spotify_track.artist,
                        reason=f"no {self._sources_label} match",
                    )
                )
            else:
                log.info("    -> %s - %s", candidate.artist, candidate.title)
                # playlist position, not the album track number
                matched.append(
                    replace(
                        candidate,
                        track_number=position,
                        collection=name,
                        track_total=total,
                    )
                )
        if not matched:
            total = len(matched) + len(unmatched)
            return Unmatched(
                url=spotify_id,
                reason=f"none of {total} tracks matched on {self._sources_label}",
            )
        return Matched(matched, unmatched)

    def _best_track(self, spotify_track: Track) -> Track | None:
        if self._catalog is not None:
            # Multi-source resolution: the catalog decides per-source order
            # (its `mode`), routing Qobuz through this matcher's own
            # strategy so the album-route fallback keeps working there.
            if self._catalog.mode == "best":
                return self._catalog.resolve_best(
                    spotify_track, self._best_on_qobuz
                )
            return self._catalog.resolve(spotify_track, self._best_on_qobuz)
        best, score = self._best_on_qobuz(spotify_track)
        return best if best is not None and score >= _THRESHOLD else None

    def _best_on_qobuz(self, spotify_track: Track) -> tuple[Track | None, float]:
        queries = [f"{spotify_track.artist} {spotify_track.title}"]
        cleaned = _clean_title(spotify_track.title)
        if cleaned and cleaned != spotify_track.title:
            # The full Spotify title can pollute the search: "Pink Floyd Money
            # - 2011 Remastered Version" makes Qobuz return Wall tracks that
            # aren't Money, and covers can outrank the original. Also search
            # with the release noise stripped and keep the best candidate.
            queries.append(f"{spotify_track.artist} {cleaned}")
        best: Track | None = None
        best_score = 0.0
        failure: Exception | None = None
        for query in queries:
            try:
                candidates = self._qobuz.search_tracks(query, limit=20)
                if not candidates:
                    # an empty page is usually a transient search hiccup, not a
                    # missing track — one retry before giving up on the query
                    log.warning("    empty search result for %r, retrying", query)
                    candidates = self._qobuz.search_tracks(query, limit=20)
            except (httpx.HTTPError, RuntimeError) as error:
                # Qobuz's search backend 400s/hangs on a few queries; lose
                # this source for the track, not the whole playlist. Keep the
                # error: if nothing matches below it must surface as a
                # retryable search failure, not as "not on Qobuz".
                log.warning("    qobuz search failed for %r: %s", query, error)
                failure = failure or error
                candidates = []
            for candidate in candidates:
                score = _score_track(spotify_track, candidate)
                if score > best_score:
                    best, best_score = candidate, score
        if best_score < _THRESHOLD and spotify_track.album:
            # Some studio tracks never surface in track search (only covers
            # and live versions do) but sit right on the album: match the
            # album, then score the wanted title against its tracks.
            try:
                best, best_score = self._best_from_album(spotify_track)
            except (httpx.HTTPError, RuntimeError) as error:
                log.warning("    qobuz album search failed: %s", error)
                failure = failure or error
        if best_score < _THRESHOLD and failure is not None:
            # Every route to this track failed on the backend. Reporting a
            # clean miss here is what silently dropped recoverable tracks
            # from a degraded run; raise so the caller marks it retryable.
            raise RuntimeError(
                f"search failed for {spotify_track.artist} - {spotify_track.title}: {failure}"
            ) from failure
        return best, best_score

    def _best_from_album(self, spotify_track: Track) -> tuple[Track | None, float]:
        best: Track | None = None
        best_score = 0.0
        for album in self._qobuz.search_albums(
            f"{spotify_track.artist} {spotify_track.album}", limit=5
        ):
            for candidate in self._qobuz.tracks(album):
                score = _score_track(spotify_track, candidate)
                if score > best_score:
                    best, best_score = candidate, score
        return best, best_score

    def _best_album(self, spotify_album: Album) -> Album | None:
        query = f"{spotify_album.artist} {spotify_album.title}"
        best: Album | None = None
        best_score = 0.0
        for candidate in self._qobuz.search_albums(query, limit=20):
            score = _similarity(spotify_album.title, candidate.title) * 0.6 + _similarity(
                spotify_album.artist, candidate.artist
            ) * 0.4
            if (
                spotify_album.tracks_count is not None
                and candidate.tracks_count == spotify_album.tracks_count
            ):
                score += 0.05
            if score > best_score:
                best, best_score = candidate, score
        return best if best_score >= _THRESHOLD else None
