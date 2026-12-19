"""Score torrent releases against an acquisition and choose one to download.

Search results are noisy: the same album can arrive as a scene FLAC, a fake
128 kbps MP3, a live bootleg, a karaoke record or an unrelated album with a
similar name.  This module is the explicit, explainable policy that answers
"which release do I download, and if none, exactly why?".

Everything here is pure: no HTTP, no clock, no filesystem.  The release-name
parser (ticket 08) has already attached ``Release.quality`` and
``Release.parsed``; the matcher never re-parses artist/album out of a title.
It only reads penalty words (``live``, ``karaoke``, ...) that the parser does
not model as fields.

The public policy is:

* :func:`score_album` — title, artist, year, track-count and edition/media
  agreement for an album (or album-pack) acquisition;
* :func:`score_track` — title, artist and duration agreement for a single
  track;
* :func:`choose` — the eleven-step selection order from ticket 09, returning
  a :class:`Selection` partitioned into ranked-selected and rejected
  candidates, every rejection carrying exactly one taxonomy reason;
* :func:`search_queries` — cleaned, deduplicated query variants;
* :class:`CandidateCache` — a run-local cache keyed by normalized query.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable

from jukebox.domain import Album, Quality, Release, Track
from jukebox.text import (
    clean_album,
    clean_title,
    duration_score,
    normalize,
    similarity,
)

__all__ = [
    "CandidateCache",
    "MATCH_THRESHOLD",
    "REASONS",
    "RankedRelease",
    "Selection",
    "choose",
    "score_album",
    "score_track",
    "search_queries",
]


# A candidate below this confidence is not a match, however healthy it is.
MATCH_THRESHOLD = 0.6

# Selection reasons, exactly the spec taxonomy (plus the search-empty reason
# the spec also names).  One rejected candidate carries exactly one of these.
REASON_NOT_MUSIC = "not music"
REASON_UNSUPPORTED = "unsupported format"
REASON_LOSSY = "only lossy (needs --allow-lossy)"
REASON_CEILING = "only above quality ceiling (needs --allow-better)"
REASON_THRESHOLD = "below match threshold"
REASON_SEEDERS = "no seeders"
REASON_NO_RELEASE = "no release found"

REASONS = (
    REASON_LOSSY,
    REASON_CEILING,
    REASON_THRESHOLD,
    REASON_SEEDERS,
    REASON_UNSUPPORTED,
    REASON_NOT_MUSIC,
)

# The reason reported when no candidate survives.  A candidate that got
# furthest through the order is the most actionable explanation, so the
# reasons are tried from the last gate to the first.
_REASON_PRIORITY = (
    REASON_SEEDERS,
    REASON_THRESHOLD,
    REASON_CEILING,
    REASON_LOSSY,
    REASON_UNSUPPORTED,
    REASON_NOT_MUSIC,
)

# Album component weights sum to 1.0.  An unknown component is neutral (0.5)
# so missing platform metadata does not punish a release.
#
# The weights cannot, on their own, keep a wrong album by the right artist
# below MATCH_THRESHOLD: a title similarity of 0.83 plus a perfect artist,
# year and track count already clears 0.6, and a long title with one extra
# word can score 0.96.  The title therefore has to pass ALBUM_TITLE_FLOOR as a
# gate *before* the other components contribute anything.
ALBUM_TITLE_WEIGHT = 0.50
ALBUM_ARTIST_WEIGHT = 0.22
ALBUM_YEAR_WEIGHT = 0.08
ALBUM_COUNT_WEIGHT = 0.10
ALBUM_EDITION_WEIGHT = 0.10
NEUTRAL = 0.5

# A title below this confidence is a different album, however well the year,
# track count and edition agree.  The value accepts punctuation/case/edition
# variants (which normalize to an exact match) and a release that merely drops
# a leading article, while rejecting near-duplicates such as "Album 2",
# "The Album", "Another Album" and "Album Live".
ALBUM_TITLE_FLOOR = 0.85

# A leading article dropped from the release title does not name another
# album ("The Wall" vs "Wall").  The reverse is not tolerated: a release that
# adds "The" to "Album" is a different album, per the near-duplicate case.
_LEADING_ARTICLES = frozenset({"the", "a", "an"})

# Track components mirror the streaming matcher: title carries most of the
# signal, artist proves identity, duration separates recordings.
TRACK_TITLE_WEIGHT = 0.60
TRACK_ARTIST_WEIGHT = 0.25
TRACK_DURATION_WEIGHT = 0.15
TRACK_TITLE_FLOOR = 0.5
TRACK_ARTIST_FLOOR = 0.5

# A Various Artists release is bookkeeping, not a performer credit.  When the
# album name agrees, give the artist component a reduced credit instead of
# letting "VA" vs "Various Artists" fail an otherwise exact album.
VA_ALBUM_FLOOR = 0.6
VA_CREDIT = 0.6

# A different real performer with the right album name is usually a cover or
# a different release, not the wanted album.
ARTIST_FLOOR = 0.34

# Shape preference is only a tie-breaker: it never changes whether a release
# passes the match threshold, only how equally good candidates rank.
PACK_BONUS = 0.05
SINGLE_BONUS = 0.05

# Penalties for releases that are the right album but the wrong *kind* of
# release.  The values are subtracted from the match score; the sum is capped
# so explainability stays sane on a "live karaoke bootleg sample".
_PENALTY_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("live", re.compile(r"(?<![A-Za-z0-9])live(?![A-Za-z0-9])", re.I), 0.30),
    ("bootleg", re.compile(r"(?<![A-Za-z0-9])bootleg(?![A-Za-z0-9])", re.I), 0.35),
    ("karaoke", re.compile(r"(?<![A-Za-z0-9])karaoke(?![A-Za-z0-9])", re.I), 0.60),
    (
        "instrumental",
        re.compile(r"(?<![A-Za-z0-9])instrumentals?(?![A-Za-z0-9])", re.I),
        0.30,
    ),
    ("tribute", re.compile(r"(?<![A-Za-z0-9])tributes?(?![A-Za-z0-9])", re.I), 0.50),
    ("cover", re.compile(r"(?<![A-Za-z0-9])covers?(?![A-Za-z0-9])", re.I), 0.35),
    ("demo", re.compile(r"(?<![A-Za-z0-9])demos?(?![A-Za-z0-9])", re.I), 0.25),
    (
        "incomplete",
        re.compile(r"(?<![A-Za-z0-9])incomplete(?![A-Za-z0-9])", re.I),
        0.40,
    ),
    ("sample", re.compile(r"(?<![A-Za-z0-9])samples?(?![A-Za-z0-9])", re.I), 0.60),
    (
        "interview",
        re.compile(r"(?<![A-Za-z0-9])interviews?(?![A-Za-z0-9])", re.I),
        0.60,
    ),
)

_UNSUPPORTED_FORMATS = frozenset(
    {"ALAC", "M4A", "WAV", "APE", "OGG", "AAC", "OPUS", "WMA", "DSD"}
)
_SUPPORTED_FORMATS = frozenset({"FLAC", "MP3"})


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RankedRelease:
    """A candidate with its match score and, when rejected, its reason."""

    release: Release
    score: float
    reason: str | None = None
    quality: Quality | None = None

    @property
    def title(self) -> str:
        return self.release.title


@dataclass(frozen=True, slots=True)
class Selection:
    """Candidates partitioned into selected (best first) and rejected.

    ``selected`` is ranked best-first so a failed download can fall through to
    the next acceptable release without re-running the policy.  Every input
    candidate appears exactly once across the two tuples.
    """

    selected: tuple[RankedRelease, ...] = ()
    rejected: tuple[RankedRelease, ...] = ()
    reason: str | None = None

    @property
    def best(self) -> Release | None:
        return self.selected[0].release if self.selected else None

    @property
    def best_score(self) -> float | None:
        return self.selected[0].score if self.selected else None

    def __bool__(self) -> bool:
        return bool(self.selected)


@dataclass
class CandidateCache:
    """Run-local candidate lists, one entry per normalized query.

    The planner searches several cleaned variants of the same name; caching
    by :func:`text.normalize` means ``"Album (Remastered)"`` and
    ``"album remastered"`` do not hit the indexer twice.
    """

    _entries: dict[str, tuple[Release, ...]] = field(default_factory=dict)

    @staticmethod
    def _key(query: str) -> str:
        return normalize(query)

    def get(self, query: str) -> tuple[Release, ...] | None:
        return self._entries.get(self._key(query))

    def put(self, query: str, releases: Iterable[Release]) -> tuple[Release, ...]:
        value = tuple(releases)
        self._entries[self._key(query)] = value
        return value

    def __contains__(self, query: object) -> bool:
        return isinstance(query, str) and self._key(query) in self._entries

    def __len__(self) -> int:
        return len(self._entries)


# ---------------------------------------------------------------------------
# Public scoring
# ---------------------------------------------------------------------------


def score_album(release: Release, acquisition: Album | Any) -> float:
    """Score ``release`` as the album described by ``acquisition``.

    ``acquisition`` may be a domain :class:`Album`, a queue ``Acquisition``
    or any object exposing ``title``/``artist``/``album``/``year`` and an
    optional track count.  The score is in ``[0, 1]`` before penalties and is
    clamped after them.
    """

    parsed = _parsed(release)
    wanted_album = _album_text(_album_for_scoring(acquisition))
    release_album = _album_text(parsed.get("album") or parsed.get("title"))
    if not wanted_album or not release_album:
        return 0.0

    release_album, credit_stripped = _strip_leading_credit(
        release_album, acquisition, parsed
    )

    penalty_hits = _penalty_hits(
        parsed, release.title, _acquisition_text(acquisition)
    )
    if not _album_title_agrees(
        wanted_album, release_album, (name for name, _ in penalty_hits)
    ):
        # A different album by the right artist, or the right album as the
        # wrong kind of release (a live/karaoke tag the request did not ask
        # for).  No combination of year, track count or edition may rescue it.
        return 0.0

    title = similarity(
        _drop_and_tokens(wanted_album), _drop_and_tokens(release_album)
    )
    artist = (
        1.0
        if credit_stripped
        else _credit_similarity(
            _acquisition_artist(acquisition), parsed.get("artist")
        )
    )

    is_va_release = bool(parsed.get("various_artists")) or _is_va(
        parsed.get("artist")
    )
    if is_va_release and title >= VA_ALBUM_FLOOR:
        # A collection credit is weaker evidence than a performer credit, but
        # it must not turn an exact album/year match into "no match".
        artist = max(artist, VA_CREDIT)

    score = (
        title * ALBUM_TITLE_WEIGHT
        + artist * ALBUM_ARTIST_WEIGHT
        + _year_score(_acquisition_year(acquisition), parsed.get("year"))
        * ALBUM_YEAR_WEIGHT
        + _count_score(_acquisition_count(acquisition), parsed) * ALBUM_COUNT_WEIGHT
        + _edition_media_score(acquisition, parsed) * ALBUM_EDITION_WEIGHT
    )

    if (
        _acquisition_artist(acquisition)
        and not _is_va(_acquisition_artist(acquisition))
        and not is_va_release
        and artist < ARTIST_FLOOR
    ):
        # Right album name, wrong real performer: a cover/tribute or a
        # different release.  Compilations take the VA branch above instead.
        score *= 0.5

    penalty = min(sum(weight for _, weight in penalty_hits), 0.95)
    return _clamp(score - penalty)


def score_track(release: Release, wanted: Track | Any) -> float:
    """Score a single-track ``release`` against ``wanted``.

    A release whose parsed album/title is the *album* rather than a track
    title scores low here; :func:`choose` falls back to :func:`score_album`
    for album packs.
    """

    parsed = _parsed(release)
    wanted_title = _track_title(wanted)
    release_title = parsed.get("title") or parsed.get("album")
    if not wanted_title or not release_title:
        return 0.0

    title = similarity(clean_title(wanted_title), clean_title(release_title))
    if title < TRACK_TITLE_FLOOR:
        return 0.0

    artist = _credit_similarity(_performer(wanted), parsed.get("artist"))
    duration = duration_score(_duration(wanted), _parsed_duration(parsed))

    compilation_credit = bool(parsed.get("various_artists")) and title >= 0.9
    if artist < TRACK_ARTIST_FLOOR:
        if not compilation_credit:
            return 0.0
        # A collection credit is weaker evidence than a performer credit.
        artist = max(artist, VA_CREDIT)

    if title < 0.9 and duration == 0.0:
        # Same-looking title but a clearly different recording.
        return 0.0

    score = (
        title * TRACK_TITLE_WEIGHT
        + artist * TRACK_ARTIST_WEIGHT
        + duration * TRACK_DURATION_WEIGHT
    )
    return _clamp(score - _penalty(parsed, release.title, _acquisition_text(wanted)))


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def choose(
    candidates: Iterable[Release],
    acquisition: Album | Track | Any,
    quality: Quality | int,
    *,
    allow_lossy: bool = False,
    allow_better: bool = False,
    min_seeders: int = 1,
) -> Selection:
    """Apply the ticket-09 selection policy to ``candidates``.

    Filter order (first failure wins, so a candidate carries one reason):

    1. non-music / unsupported format;
    2. lossy unless ``allow_lossy``;
    3. above the ``quality`` ceiling unless ``allow_better``;
    4. below :data:`MATCH_THRESHOLD`;
    5. fewer than ``min_seeders`` seeders (unknown health is neutral).

    Acceptable candidates are ranked by:

    6. quality tier (the ceiling is a cap, not a target);
    7. bitrate inside the lossy tier (320 beats 128);
    8. match score, plus a shape bonus that only breaks ties — album packs
       for an album, single-track releases for a track;
    9. more seeders;
    10. smaller payload;
    11. a stable info-hash/title key, so identical inputs always select the
        same release.
    """

    ceiling = Quality(quality)
    selected: list[RankedRelease] = []
    rejected: list[RankedRelease] = []

    for release in candidates:
        parsed = _parsed(release)
        score = _match_score(release, acquisition)
        failure = _format_failure(release, parsed)
        release_quality = _release_quality(release)
        effective_quality = _effective_quality(release, release_quality)

        if failure is None and release_quality is Quality.LOSSY and not allow_lossy:
            failure = REASON_LOSSY
        if (
            failure is None
            and not allow_better
            and effective_quality is not None
            and effective_quality > ceiling
        ):
            failure = REASON_CEILING
        if failure is None and score < MATCH_THRESHOLD:
            failure = REASON_THRESHOLD
        if (
            failure is None
            and release.seeders is not None
            and release.seeders < min_seeders
        ):
            failure = REASON_SEEDERS

        ranked = RankedRelease(
            release=release,
            score=score,
            reason=failure,
            quality=effective_quality,
        )
        if failure is None:
            selected.append(ranked)
        else:
            rejected.append(ranked)

    selected.sort(key=lambda entry: _rank_key(entry, acquisition))
    reason = _selection_reason(selected, rejected)
    return Selection(selected=tuple(selected), rejected=tuple(rejected), reason=reason)


def _selection_reason(
    selected: list[RankedRelease], rejected: list[RankedRelease]
) -> str | None:
    if selected:
        return None
    if not rejected:
        return REASON_NO_RELEASE
    present = {entry.reason for entry in rejected}
    for reason in _REASON_PRIORITY:
        if reason in present:
            return reason
    return REASON_THRESHOLD


def _rank_key(entry: RankedRelease, acquisition: Album | Track | Any) -> tuple:
    """Ascending sort key; lower wins.

    Tuple order is the selection order: tier, bitrate, sample rate, bit depth,
    score+shape, seeders, payload, stable identity.  ``-x`` therefore means
    "more is better".

    The quality ladder has only three rungs, so 24/48 and 24/96 share the
    ``HIRES_96`` tier.  Without the sample-rate key a 24/48 release with a
    better year match (or more seeders) wins over a 24/96 master of the same
    album.  Rate and depth therefore refine a tier before match score does.
    """

    tier = int(entry.quality) if entry.quality is not None else -1
    parsed = _parsed(entry.release)
    bitrate = _as_int(parsed.get("bitrate")) or 0
    sample_rate = _as_float(parsed.get("sample_rate")) or 0.0
    bit_depth = _as_int(parsed.get("bit_depth")) or 0
    seeders = entry.release.seeders if entry.release.seeders is not None else 0
    size = entry.release.size if entry.release.size is not None else math.inf
    score = entry.score + _shape_bonus(entry.release, acquisition)
    return (
        -tier,
        -bitrate,
        -sample_rate,
        -bit_depth,
        -score,
        -seeders,
        size,
        _stable_key(entry.release),
    )


def _shape_bonus(release: Release, acquisition: Album | Track | Any) -> float:
    is_pack = _looks_like_pack(_parsed(release))
    if _is_track_acquisition(acquisition):
        return 0.0 if is_pack else SINGLE_BONUS
    return PACK_BONUS if is_pack else 0.0


def _match_score(release: Release, acquisition: Album | Track | Any) -> float:
    if not _is_track_acquisition(acquisition):
        return score_album(release, acquisition)
    track_score = score_track(release, acquisition)
    # A single track may fall back to an album pack.  It can appear on more
    # than one album (a compilation, a soundtrack), so every known album is
    # scored as a pack and the best one wins.
    for album in _album_names(acquisition):
        track_score = max(
            track_score,
            score_album(release, _with_album(acquisition, album)),
        )
    return track_score


class _AlbumOverride:
    """A lightweight view of a duck-typed acquisition with another album.

    ``dataclasses.replace`` only works on dataclass instances, but the
    matcher documents duck-typed acquisitions (SimpleNamespace, custom
    objects).  This forwards every other attribute to the original.
    """

    def __init__(self, source: Any, album: str) -> None:
        self._source = source
        self._album = album

    @property
    def album(self) -> str:
        return self._album

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


def _with_album(acquisition: Any, album: str) -> Any:
    try:
        return replace(acquisition, album=album)
    except TypeError:
        return _AlbumOverride(acquisition, album)


# ---------------------------------------------------------------------------
# Query building
# ---------------------------------------------------------------------------


def search_queries(acquisition: Album | Track | Any) -> tuple[str, ...]:
    """Cleaned, deduplicated indexer queries for ``acquisition``.

    Album acquisitions search ``artist album`` and cleaned variants, plus the
    year-qualified form.  A track searches ``artist title`` and its cleaned
    form, and also ``artist album`` when album metadata exists so an album
    pack is still discoverable.
    """

    artist = (_acquisition_artist(acquisition) or "").strip()
    year = _acquisition_year(acquisition)
    queries: list[str] = []

    if _is_track_acquisition(acquisition):
        title = (_track_title(acquisition) or "").strip()
        for variant in _title_variants(title):
            _add_artist_queries(queries, artist, variant)
        for album in _album_names(acquisition):
            for variant in _title_variants(album):
                _add_artist_queries(queries, artist, variant)
                if year is not None:
                    _add_artist_queries(queries, artist, f"{variant} {year}")
    else:
        album = (_album_for_scoring(acquisition) or "").strip()
        for variant in _title_variants(album):
            _add_artist_queries(queries, artist, variant)
            if year is not None:
                _add_artist_queries(queries, artist, f"{variant} {year}")

    return tuple(queries)


def _artist_variants(artist: str) -> tuple[str, ...]:
    """The credit as written, plus its lead performer when a joint one.

    Platforms credit collaborators as "Miley Cyrus, Billy Idol" while an
    album pack is credited to "Miley Cyrus" alone; searching the joint string
    finds nothing.  The full credit is always kept first so a comma that is
    part of a name ("Tyler, The Creator") still gets its exact query.
    """

    variants = [artist]
    lead = artist.split(",", 1)[0].strip()
    if (
        lead
        and len(lead.split()) >= 2
        and normalize(lead) != normalize(artist)
    ):
        variants.append(lead)
    return tuple(variants)


def _add_artist_queries(queries: list[str], artist: str, title: str) -> None:
    for variant in _artist_variants(artist):
        _add_query(queries, variant, title)


def _title_variants(text: str) -> tuple[str, ...]:
    cleaned = clean_title(text)
    album_cleaned = clean_album(text)
    base = (text, cleaned, album_cleaned, clean_album(cleaned))
    # Indexer results often drop a leading article: the only lossless
    # "Sound of Madness" pack is named without the "The" the platform
    # metadata carries.  Keep the exact form first, then the stripped one.
    variants = base + tuple(
        stripped
        for value in base
        if (stripped := re.sub(r"(?i)^(?:the|a|an)\s+", "", value or "").strip())
        and stripped != value
    )
    seen: set[str] = set()
    result: list[str] = []
    for value in variants:
        value = " ".join((value or "").split())
        key = normalize(value)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(value)
    return tuple(result)


def _add_query(queries: list[str], artist: str, title: str) -> None:
    title = " ".join(title.split())
    if not title:
        return
    query = f"{artist} {title}" if artist else title
    key = normalize(query)
    if not key or any(normalize(existing) == key for existing in queries):
        return
    queries.append(query)


# ---------------------------------------------------------------------------
# Acquisition/domain adapters (duck-typed: Album, Track, queue Acquisition)
# ---------------------------------------------------------------------------


def _is_track_acquisition(acquisition: Any) -> bool:
    if isinstance(acquisition, Track):
        return True
    kind = getattr(acquisition, "kind", None)
    if kind is not None:
        return str(kind).casefold() == "track"
    # A plain object: an album has an album-level title/count, a track has
    # an album reference and a duration.
    if getattr(acquisition, "album", None) is None:
        return False
    return hasattr(acquisition, "duration_seconds") and not hasattr(
        acquisition, "tracks_count"
    )


def _acquisition_album(acquisition: Any) -> str | None:
    """The album name, or ``None`` when the object names no album.

    A domain :class:`Album` *is* its title; a :class:`Track` and a queue
    ``Acquisition`` carry the album in ``album``.  Keeping these separate is
    what lets a track fall back to an album pack only when an album is known.
    """

    if isinstance(acquisition, Album):
        return acquisition.title
    return getattr(acquisition, "album", None)


def _album_for_scoring(acquisition: Any) -> str | None:
    album = _acquisition_album(acquisition)
    if album:
        return album
    if _is_track_acquisition(acquisition):
        return None
    return getattr(acquisition, "title", None)


def _album_names(acquisition: Any) -> tuple[str, ...]:
    """Every album that may carry the wanted recording, primary first.

    A track can live on its original album, a compilation and a soundtrack.
    The platform fills ``alternate_albums`` from its catalogue; the matcher
    treats each as a possible pack and may download one of them.
    """

    names: list[str] = []
    seen: set[str] = set()
    for name in (_acquisition_album(acquisition),) + tuple(
        getattr(acquisition, "alternate_albums", ()) or ()
    ):
        if not name:
            continue
        folded = normalize(name)
        if not folded or folded in seen:
            continue
        seen.add(folded)
        names.append(str(name))
    return tuple(names)


def _track_title(acquisition: Any) -> str | None:
    if isinstance(acquisition, Album):
        return acquisition.title
    return getattr(acquisition, "title", None)


def _acquisition_artist(acquisition: Any) -> str:
    """The album-level credit: album artist wins over track artist."""

    return (
        getattr(acquisition, "album_artist", None)
        or getattr(acquisition, "artist", None)
        or ""
    )


def _performer(acquisition: Any) -> str:
    """The performing credit of a single track (not the collection credit)."""

    if isinstance(acquisition, Album):
        return acquisition.artist or ""
    return getattr(acquisition, "artist", None) or _acquisition_artist(acquisition)


def _acquisition_year(acquisition: Any) -> int | None:
    return _as_int(getattr(acquisition, "year", None))


def _acquisition_count(acquisition: Any) -> int | None:
    for name in ("tracks_count", "track_count", "track_total"):
        value = _as_int(getattr(acquisition, name, None))
        if value:
            return value
    tracks = getattr(acquisition, "tracks", ()) or ()
    try:
        return len(tracks) or None
    except TypeError:
        return None


def _acquisition_text(acquisition: Any) -> str:
    parts = [
        _acquisition_artist(acquisition),
        _acquisition_album(acquisition) or "",
        _track_title(acquisition) or "",
    ]
    return " ".join(part for part in parts if part)


def _is_va(value: str | None) -> bool:
    if not value:
        return False
    return normalize(value) in {"va", "v a", "various", "various artists"}


# ---------------------------------------------------------------------------
# Release adapters
# ---------------------------------------------------------------------------


def _parsed(release: Release) -> dict[str, Any]:
    parsed = getattr(release, "parsed", None)
    return parsed if isinstance(parsed, dict) else {}


def _release_quality(release: Release) -> Quality | None:
    if release.quality is not None:
        return release.quality
    raw = _parsed(release).get("quality")
    if raw is not None:
        try:
            return Quality(int(raw))
        except (TypeError, ValueError):
            pass
    if str(_parsed(release).get("format") or "").upper() == "MP3":
        return Quality.LOSSY
    return None


def _effective_quality(
    release: Release, quality: Quality | None
) -> Quality | None:
    """Tier used for ceiling and ranking, defaulting unknown FLAC to CD.

    The parser deliberately leaves an incomplete FLAC spec as ``None`` so the
    importer probes the bytes.  For selection we must still place it
    somewhere: CD is the conservative floor (never above a CD ceiling, and
    always below a known Hi-Res release).

    A release that names no codec but *does* name a bit depth above 16 bits
    cannot be a lossy file and cannot be CD, whatever codec it turns out to
    be; it is ranked at the Hi-Res rung its depth and rate imply.  The
    importer still probes the bytes and rejects anything it cannot import,
    so this only changes what gets tried first.
    """

    if quality is not None:
        return quality
    parsed = _parsed(release)
    if str(parsed.get("format") or "").upper() == "FLAC":
        return Quality.CD
    depth = _as_int(parsed.get("bit_depth")) or 0
    if depth > 16:
        rate = _as_float(parsed.get("sample_rate")) or 0.0
        return Quality.HIRES_192 if rate > 96 else Quality.HIRES_96
    return None


def _format_failure(release: Release, parsed: dict[str, Any]) -> str | None:
    warnings = parsed.get("warnings") or ()
    if parsed.get("not_music") or "not_music" in warnings:
        return REASON_NOT_MUSIC

    fmt = str(parsed.get("format") or "").upper()
    unknown = "unknown_format" in warnings
    if "unsupported_format" in warnings and not unknown:
        return REASON_UNSUPPORTED
    if fmt in _UNSUPPORTED_FORMATS:
        return REASON_UNSUPPORTED
    if fmt and fmt not in _SUPPORTED_FORMATS:
        return REASON_UNSUPPORTED
    if not fmt and _release_quality(release) is None:
        # The title does not advertise a format.  The README promises that
        # such a release is probed after download and classified from its
        # bytes, so it must reach selection; rejecting it here made live
        # FLAC packs (and single-image albums) invisible.  Known-unsupported
        # formats above still fail immediately.
        return None
    return None


def _looks_like_pack(parsed: dict[str, Any]) -> bool:
    count = _as_int(parsed.get("track_count"))
    if count is not None and count > 1:
        return True
    discs = _as_int(parsed.get("disc_count"))
    if discs is not None and discs > 1:
        return True
    disc = _as_int(parsed.get("disc_number"))
    return disc is not None and disc > 1


# ---------------------------------------------------------------------------
# Component scorers
# ---------------------------------------------------------------------------


def _album_text(value: str | None) -> str:
    if not value:
        return ""
    return clean_album(clean_title(value))


def _drop_and_tokens(value: str | None) -> str:
    """Compare album names without the ``&``/``and`` connector.

    Indexers frequently drop the ampersand: ``Apocalypse & Chill`` arrives as
    ``Apocalypse Chill``.  ``normalize`` expands ``&`` to ``and`` so the two
    strings no longer match.  The connector carries no album identity, so it
    is ignored on both sides.
    """

    return " ".join(
        token for token in normalize(value).split() if token != "and"
    )


def _album_title_agrees(
    wanted: str, release: str, release_kind: Iterable[str] = ()
) -> bool:
    """Whether ``release`` names the same album as ``wanted``.

    Character similarity alone is not enough.  It is length-normalized, so a
    single extra word disappears on a long title ("The Dark Side of the Moon"
    vs "The Dark Side of the Moon 2" is 0.96) and still clears the threshold
    on a short one once year and track count are perfect ("Album 2" is 0.83).
    A whole word that the request does not name changes which album this is.

    ``release_kind`` carries release-kind tags (live, karaoke, ...) that the
    parser stripped from the album name; they are treated as part of the
    release title, so "Album Live" is not the studio album.
    """

    wanted_tokens = _drop_and_tokens(wanted).split()
    release_tokens = _drop_and_tokens(release).split()
    release_tokens.extend(release_kind)
    if not wanted_tokens or not release_tokens:
        return False
    if wanted_tokens == release_tokens:
        return True
    if (
        len(wanted_tokens) == len(release_tokens) + 1
        and wanted_tokens[0] in _LEADING_ARTICLES
        and wanted_tokens[1:] == release_tokens
    ):
        # A release may omit a leading article ("The Wall" -> "Wall").
        return True

    wanted_set = set(wanted_tokens)
    release_set = set(release_tokens)
    if release_set > wanted_set:
        # The release adds a word ("Album 2", "The Album", "Another Album",
        # "Album Live", "... Moon 2").
        return False
    if release_set < wanted_set:
        # A missing non-article word names a different album ("Album 2" ->
        # "Album").
        return False

    # Same words in a different order or with a repeated word, or a spelling
    # variant: fall back to fuzzy matching.  A change in word count is still a
    # different album (the dropped-article case returned above), so a typo or
    # spelling variant must keep the same number of words.
    if len(wanted_tokens) != len(release_tokens):
        return False
    return similarity(wanted, release) >= ALBUM_TITLE_FLOOR


def _strip_leading_credit(
    release_album: str, acquisition: Any, parsed: dict[str, Any]
) -> tuple[str, bool]:
    """Drop a performer prefix from a title that has no separator.

    Some indexers write ``Artist Album Year FORMAT GROUP`` with spaces only.
    The parser refuses to invent a boundary, so the whole string becomes the
    album and the release fails the album gate.  When the acquisition's
    artist is a literal prefix, the boundary is not a guess: remove it and
    treat the credit as proven.  A title such as
    ``Miley Cyrus Plastic Hearts 24BIT WEBFLAC`` then matches
    ``Plastic Hearts``.
    """

    if not release_album or parsed.get("artist"):
        return release_album, False
    for credit in _artist_variants(_acquisition_artist(acquisition)):
        words = credit.split()
        if not words:
            continue
        pattern = (
            r"^\s*"
            + r"\s+".join(re.escape(word) for word in words)
            + r"\s+(?=\S)"
        )
        match = re.match(pattern, release_album, re.IGNORECASE)
        if match is None:
            continue
        remainder = release_album[match.end() :].strip()
        if remainder:
            return remainder, True
    return release_album, False


def _credit_similarity(credit: str | None, name: Any) -> float:
    """Similarity of a (possibly joint) credit to a release's artist name.

    A track can be credited "Miley Cyrus, Billy Idol" while the pack is
    credited to the lead performer alone.  Comparing the joint string directly
    scores 0.67, under the artist floor, and halves the album score.  The lead
    performer therefore competes with the full credit and the better wins.
    """

    if not credit:
        return 0.0
    got = None if name is None else str(name)
    if not got:
        return 0.0
    best = similarity(credit, got)
    lead = credit.split(",", 1)[0].strip()
    if lead and len(lead.split()) >= 2:
        best = max(best, similarity(lead, got))
    return best


def _year_score(wanted: int | None, got: Any) -> float:
    got_year = _as_int(got)
    if wanted is None or got_year is None:
        return NEUTRAL

    return 1.0 if abs(wanted - got_year) <= 1 else 0.0


def _count_score(wanted: int | None, parsed: dict[str, Any]) -> float:
    got = _as_int(parsed.get("track_count"))
    if wanted is None or got is None:
        return NEUTRAL

    discs = _as_int(parsed.get("disc_count")) or 1
    if got != wanted and discs > 1 and got * discs == wanted:
        # "2CD 12 tracks" means 12 per disc: the pack carries 24.
        got = wanted

    difference = abs(got - wanted)
    if difference == 0:
        return 1.0
    if difference <= 1:
        return 0.75
    return 0.0


def _edition_media_score(acquisition: Any, parsed: dict[str, Any]) -> float:
    parts: list[float] = []

    wanted_edition = normalize(getattr(acquisition, "edition", None) or "")
    release_editions = parsed.get("editions") or ()
    if wanted_edition:
        if any(
            normalize(str(edition)) == wanted_edition
            or wanted_edition in normalize(str(edition))
            for edition in release_editions
        ):
            parts.append(1.0)
        elif not release_editions:
            parts.append(NEUTRAL)
        else:
            parts.append(0.0)

    wanted_media = normalize(getattr(acquisition, "media", None) or "")
    release_media = normalize(parsed.get("media"))
    if wanted_media and release_media:
        parts.append(1.0 if wanted_media == release_media else 0.5)

    if not parts:
        return NEUTRAL
    return sum(parts) / len(parts)


def _duration(wanted: Any) -> int | None:
    return _as_int(
        getattr(wanted, "duration_seconds", None)
        or getattr(wanted, "duration", None)
    )


def _parsed_duration(parsed: dict[str, Any]) -> int | None:
    return _as_int(parsed.get("duration_seconds") or parsed.get("duration"))


# ---------------------------------------------------------------------------
# Penalties and helpers
# ---------------------------------------------------------------------------


def _penalty_hits(
    parsed: dict[str, Any], raw_title: str, acquisition_text: str
) -> tuple[tuple[str, float], ...]:
    """Penalty concepts on the release that the request did not name.

    An acquisition for ``Live at Wembley`` must not be penalised merely for
    being live, so a keyword present in the wanted album/artist/title is not
    treated as release noise.  Returning the names as well as the weights lets
    the album title gate treat them as extra title words.
    """

    haystack = " ".join(
        [raw_title, *(str(edition) for edition in parsed.get("editions") or ())]
    )
    return tuple(
        (name, weight)
        for name, pattern, weight in _PENALTY_PATTERNS
        if not _contains_word(acquisition_text, name) and pattern.search(haystack)
    )


def _penalty(
    parsed: dict[str, Any], raw_title: str, acquisition_text: str
) -> float:
    """Sum the release-kind penalties, skipping concepts the request names."""

    total = sum(
        weight
        for _, weight in _penalty_hits(parsed, raw_title, acquisition_text)
    )
    return min(total, 0.95)


def _contains_word(text: str, word: str) -> bool:
    if not text:
        return False
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])",
            text,
            re.IGNORECASE,
        )
    )


def _stable_key(release: Release) -> str:
    identity = (
        release.info_hash
        or release.guid
        or release.torrent_url
        or release.magnet_url
        or f"{release.indexer or ''}|{release.title}|{release.size}"
    )
    return normalize(str(identity))


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))
