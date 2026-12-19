"""Parse a torrent release name into the fields acquisition needs.

A release title is the only description of a torrent before it is downloaded::

    Artist - Album (2019) [FLAC 24-96]
    Artist-Album-2019-WEB-FLAC
    VA - Compilation (2005) [MP3 320]

The parser is deliberately conservative.  It never guesses a tier from an
incomplete spec: ``FLAC`` without a bit depth and sample rate classifies as
``None`` so the importer can probe the actual audio after download.  Unknown
fields stay ``None``.  No function here performs I/O and ``parse_release``
never raises on arbitrary text.

``Release.parsed`` stores the JSON-safe result of :meth:`ParsedRelease.as_dict`;
the provider category is only a hint and never overrides a title that says
``FLAC``.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, replace
from typing import Any

from jukebox.domain import Quality, Release

__all__ = ["ParsedRelease", "classify_quality", "parse_release"]


# ---------------------------------------------------------------------------
# Recognisers
# ---------------------------------------------------------------------------

# Longest/most specific first.  ``M4A`` is intentionally treated as its own
# unsupported format rather than as AAC: we cannot tell whether an M4A holds
# lossless ALAC or lossy AAC from the name alone, so it never becomes a tier.
_FORMATS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "FLAC",
        re.compile(
            # "WEBFLAC", "WEB-FLAC" and "WEB FLAC" are the same codec.  A bare
            # word-boundary pattern missed the compound because the preceding
            # "B" is alphanumeric, so a 24-bit WEBFLAC release was rejected as
            # an unsupported format.
            r"(?<![A-Za-z0-9])(?:web[\s._-]?)?flac(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
    ),
    ("ALAC", re.compile(r"(?<![A-Za-z0-9])alac(?![A-Za-z0-9])", re.IGNORECASE)),
    ("M4A", re.compile(r"(?<![A-Za-z0-9])m4a(?![A-Za-z0-9])", re.IGNORECASE)),
    ("WAV", re.compile(r"(?<![A-Za-z0-9])wav(?![A-Za-z0-9])", re.IGNORECASE)),
    ("APE", re.compile(r"(?<![A-Za-z0-9])ape(?![A-Za-z0-9])", re.IGNORECASE)),
    ("MP3", re.compile(r"(?<![A-Za-z0-9])mp3(?![A-Za-z0-9])", re.IGNORECASE)),
    ("OGG", re.compile(r"(?<![A-Za-z0-9])ogg(?![A-Za-z0-9])", re.IGNORECASE)),
    ("AAC", re.compile(r"(?<![A-Za-z0-9])aac(?![A-Za-z0-9])", re.IGNORECASE)),
    ("OPUS", re.compile(r"(?<![A-Za-z0-9])opus(?![A-Za-z0-9])", re.IGNORECASE)),
    ("WMA", re.compile(r"(?<![A-Za-z0-9])wma(?![A-Za-z0-9])", re.IGNORECASE)),
    ("DSD", re.compile(r"(?<![A-Za-z0-9])dsd(?![A-Za-z0-9])", re.IGNORECASE)),
)

_UNSUPPORTED_FORMATS = frozenset(
    {"ALAC", "M4A", "WAV", "APE", "OGG", "AAC", "OPUS", "WMA", "DSD"}
)

# ``CD`` must not swallow ``CD1`` / ``CD 1``: those are disc markers, not
# media.  The negative lookahead is the exact bug this ticket calls out.
_MEDIA: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "WEB-DL",
        re.compile(r"(?<![A-Za-z0-9])web[\s._-]?dl(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "Blu-ray",
        re.compile(r"(?<![A-Za-z0-9])blu[\s._-]?ray(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    ("SACD", re.compile(r"(?<![A-Za-z0-9])sacd(?![A-Za-z0-9])", re.IGNORECASE)),
    (
        "CDR",
        re.compile(r"(?<![A-Za-z0-9])cd[\s._-]?r(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "Vinyl",
        re.compile(r"(?<![A-Za-z0-9])(?:vinyl|vinil)(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    ("DVD", re.compile(r"(?<![A-Za-z0-9])dvd(?![A-Za-z0-9])", re.IGNORECASE)),
    (
        "CD",
        re.compile(
            r"(?<![A-Za-z0-9])cd(?![A-Za-z0-9])(?![\s._-]*\d)", re.IGNORECASE
        ),
    ),
    ("WEB", re.compile(r"(?<![A-Za-z0-9])web(?![A-Za-z0-9])", re.IGNORECASE)),
    (
        "Digital",
        re.compile(r"(?<![A-Za-z0-9])digital(?![A-Za-z0-9])", re.IGNORECASE),
    ),
)

# 16/44.1, 16-44, 24/96, 24-96, 24bit-192kHz, 24-bit/96 kHz, [24/44],
# 24 bit / 96 kHz.  The optional unit is part of the pair: without it the
# depth/rate pass eats "24bit-192" and strands "kHz" in the album title.
# The unit may carry a hyphen ("24-bit/96") as well as no separator at all
# ("24bit/96"); both are common in WEB release names, and missing the depth
# left a Hi-Res release looking like an unknown FLAC spec.
_DEPTH_RATE_RE = re.compile(
    r"(?<!\d)(16|24|32)\s*(?:[-\s]?\s*(?:bit|bits))?\s*[/\-x×]\s*"
    r"(\d{2,3}(?:\.\d+)?)\s*(?:k?hz)?(?!\d)",
    re.IGNORECASE,
)
# "24 192" / "24 96": a bare space-separated depth/rate pair.  Common in
# vinyl-rip names ("Meteora [German Vinyl 24 192 FLAC]").  Only trusted when
# the name already names FLAC, so a track number cannot become a spec.
# LimeTorrents shortens 44.1/88.2/176.4 to 44/88/176; those are normalised
# after the match so a 24/44.1 release is not ranked as an unknown spec.
_SPACED_DEPTH_RATE_RE = re.compile(
    r"(?<!\d)(16|24|32)\s+"
    r"(384|352\.8|192|176\.4|176|96|88\.2|88|48|44\.1|44)(?!\d)",
    re.IGNORECASE,
)
# "24.192": a dot-separated depth/rate pair, common in vinyl-rip names
# ("The Strange Case Of... [FLAC 24.192]").  Only trusted when the name
# already names FLAC, for the same reason as the spaced form; the elided
# "44" shorthand is deliberately not accepted here because "24.44" reads
# like a decimal number.
_DOTTED_DEPTH_RATE_RE = re.compile(
    r"(?<!\d)(16|24|32)\."
    r"(384|352\.8|192|176\.4|96|88\.2|48|44\.1)(?!\d)",
    re.IGNORECASE,
)
# 24bit, 24 bits, 24-bit
_BIT_DEPTH_RE = re.compile(
    r"(?<!\d)(16|24|32)\s*[-\s]?\s*(?:bit|bits)(?!\w)", re.IGNORECASE
)
# 96kHz, 44.1 kHz, 192hz
_SAMPLE_RATE_RE = re.compile(
    r"(?<!\d)(\d{2,3}(?:\.\d+)?)\s*(?:k?hz)(?!\w)", re.IGNORECASE
)
# 320, 320kbps, 256 kbit/s
_BITRATE_RE = re.compile(
    r"(?<!\d)(\d{2,3})\s*(?:kbps|kbit(?:/s)?)(?!\w)", re.IGNORECASE
)
# "Hi-Res" / "Hi Res" / "HiRes" / "High Resolution" marks a release as
# Hi-Res without saying which sample rate.  A 24-bit title carrying this tag
# is ranked as the 96 kHz rung of the ladder; the importer still probes the
# bytes and reports the real rate.
_HIRES_TAG_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:hi[\s._-]?res(?:olution)?|high[\s._-]?resolution)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# V0, V2 (LAME VBR preset)
_VBR_RE = re.compile(r"(?<![A-Za-z0-9])v([0-9])(?![A-Za-z0-9])", re.IGNORECASE)

# CD1, CD 1, Disc 2, Disk-3, CD 1 of 2
_DISC_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:cd|disc|disk)[\s._-]*([1-9])"
    r"(?:[\s._-]*(?:of|/)[\s._-]*([1-9]))?(?![0-9])",
    re.IGNORECASE,
)
# 2CD, 2xCD, 3-Disc, 2 Vinyl, 2LP
_MULTI_DISC_RE = re.compile(
    r"(?<![A-Za-z0-9])([2-9]|1[0-9])[\s._-]*[xX]?[\s._-]*"
    r"(?:cd|disc|disk|vinyl|lp)s?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# 1-01, 2-03: disc-track numbering
_DISC_TRACK_RE = re.compile(r"(?<!\d)([1-9])-(\d{2})(?!\d)")
# 12 tracks, 12-tracks, 9 songs
_TRACK_COUNT_RE = re.compile(
    r"(?<!\d)(\d{1,3})[\s._-]*(?:tracks?|songs?|tunes?)(?!\w)", re.IGNORECASE
)

_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")
_BRACKET_RE = re.compile(r"[\(\[\{]([^\(\)\[\]\{\}]*)[\)\]\}]")

#: "FLAC Album" / "Mp3 320kbps Album" put the release type after the format.
#: Only that shape is stripped, so "The White Album" keeps its title.
_RELEASE_TYPE_ALBUM = re.compile(
    r"(?i)(?:\b(?:flac|alac|m4a|wav|ape|mp3|ogg|aac|opus|wma|dsd)\b"
    r"|\b\d{2,3}\s*(?:kbps|kbit)\b)\s+albums?\b"
)

#: Pictographs sites append to release names ("[PMEDIA] ⭐️").  They are
#: decoration, not part of the artist, album or title.
_EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\u2600-\u27bf\u2b00-\u2bff\ufe0f\u200d]"
)

_EDITION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Deluxe", re.compile(r"(?<![A-Za-z0-9])deluxe(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Expanded", re.compile(r"(?<![A-Za-z0-9])expanded(?![A-Za-z0-9])", re.IGNORECASE)),
    (
        "Remastered",
        re.compile(r"(?<![A-Za-z0-9])remaster(?:ed)?(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "Anniversary",
        re.compile(r"(?<![A-Za-z0-9])anniversary(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    ("Mono", re.compile(r"(?<![A-Za-z0-9])mono(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Stereo", re.compile(r"(?<![A-Za-z0-9])stereo(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Live", re.compile(r"(?<![A-Za-z0-9])live(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Bootleg", re.compile(r"(?<![A-Za-z0-9])bootleg(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Demo", re.compile(r"(?<![A-Za-z0-9])demos?(?![A-Za-z0-9])", re.IGNORECASE)),
    (
        "Instrumental",
        re.compile(r"(?<![A-Za-z0-9])instrumentals?(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    ("Karaoke", re.compile(r"(?<![A-Za-z0-9])karaoke(?![A-Za-z0-9])", re.IGNORECASE)),
    (
        "Soundtrack",
        re.compile(r"(?<![A-Za-z0-9])(?:soundtrack|ost)(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    ("Score", re.compile(r"(?<![A-Za-z0-9])scores?(?![A-Za-z0-9])", re.IGNORECASE)),
)

# A trailing edition phrase is stripped from the album title, but only when it
# is unambiguously an edition.  ``Live at Wembley`` therefore survives as part
# of the album while a trailing ``Live`` is treated as the edition tag.
_EDITION_TAIL_RE = re.compile(
    r"""(?:[\s\-–—_.:,]+|^)
    (?:
        (?:\d+(?:st|nd|rd|th)[\s._-]+)?anniversary(?:[\s._-]+edition)?
      | (?:super[\s._-]+|special[\s._-]+|limited[\s._-]+|collector'?s?[\s._-]+)?deluxe(?:[\s._-]+edition)?
      | expanded(?:[\s._-]+edition)?
      | remaster(?:ed)?(?:[\s._-]+edition)?
      | special(?:[\s._-]+edition)?
      | limited(?:[\s._-]+edition)?
      | collector'?s?(?:[\s._-]+edition)?
      | bonus(?:[\s._-]+(?:tracks?|disc))?
      | mono(?:[\s._-]+version)?
      | stereo(?:[\s._-]+version)?
      | live(?:[\s._-]+(?:album|edition|version))?
      | bootleg
      | demos?
      | instrumentals?
      | karaoke(?:[\s._-]+version)?
      | soundtrack
      | ost
      | score
      | reissue
      | version
      | edition
    )\s*$""",
    re.IGNORECASE | re.VERBOSE,
)

# Words that make a bracketed group pure release metadata.  Used only after
# the technical patterns have been removed from the group's contents.
_INFO_FILLER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:edition|version|versions|lossless|hires|hi|res|high|"
    r"resolution|digital|download|rip|proper|repack|retail|scene|bit|bits|"
    r"khz|hz|kbps|kbit|of|and|the|original|motion|picture|soundtrack|ost|"
    r"bonus|track|tracks|disc|disk|cd|vol|volume|deluxe|expanded|remaster|"
    r"log|cue|scans|checksums?|album|albums|"
    r"remastered|anniversary|mono|stereo|live|bootleg|demo|instrumental|"
    r"karaoke|score|reissue|special|limited|collector'?s?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# Bitrates worth recognising without an explicit unit when a title already
# names MP3.  192 is handled separately for FLAC, where it means a sample rate.
_BARE_BITRATES = frozenset(
    {32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320}
)
# Values that cannot be confused with a common sample rate when the codec is
# absent.  48/96/192 stay context-dependent.
_UNAMBIGUOUS_BARE_BITRATES = _BARE_BITRATES - {48, 96, 192}
_BARE_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{2,3})(?![\d.A-Za-z])"
    r"(?!\s*(?:bit|bits|khz|hz|kbps|kbit))",
    re.IGNORECASE,
)

# Strong non-music signals.  ``Blu-ray`` alone is deliberately absent: it is
# also a legitimate music medium.  Resolution, video codecs, rips and TV
# numbering are unambiguous.
_VIDEO_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|1080p|720p|480p|uhd|x264|x265|h\.?264|"
    r"h\.?265|hevc|avc|xvid|divx|bdrip|brrip|dvdrip|hdrip|webrip|camrip|"
    r"telesync|remux|mkv|mp4)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_TV_RE = re.compile(r"(?<![A-Za-z0-9])s\d{1,2}e\d{1,2}(?![A-Za-z0-9])", re.IGNORECASE)
_GAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:skidrow|fitgirl|razor1911|hoodlum|elamigos|repack|"
    r"ps4|ps5|xbox|nintendo)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_VIDEO_SCENE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:blu[\s._-]?ray|bdrip|brrip|dvdrip|webrip|hdtv)"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SOFTWARE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:adobe|photoshop|illustrator|indesign|microsoft|"
    r"matlab|autocad|coreldraw|sketchup|keygen|x64|x86)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Words that are also ordinary music vocabulary ("Crack the Skye", "Switch",
# "Windows", "Empress").  On their own they must not override a release that
# is shaped and tagged like music; they only flag a title when nothing else
# identifies it as an audio release.
_AMBIGUOUS_TITLE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:4k|avi|codex|plaza|empress|reloaded|gog|switch|"
    r"office|windows|serial|crack|license|installer)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# The spaced separator is what makes "Artist - Album" a release shape; dotted
# scene names ("Movie.Name.2019") intentionally do not match.
_MUSIC_SEPARATOR_RE = re.compile(r"\s+-\s+|\s*[–—]\s*")
_CATEGORY_NON_MUSIC_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:movie|movies|film|video|tv|television|game|games|"
    r"console|software|application|applications|book|books|ebook|ebooks|xxx|"
    r"adult)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_EDITIONS = {name for name, _ in _EDITION_PATTERNS}
_EDITIONS_CASEFOLD = {name.casefold() for name in _EDITIONS}

# All separator-bearing technical patterns.  A scene name is tokenised only
# after these are blanked out, so ``WEB-DL`` and ``16-44`` do not turn into
# two album words.
_SCENE_REMOVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    *(pattern for _, pattern in _FORMATS),
    _DEPTH_RATE_RE,
    _SPACED_DEPTH_RATE_RE,
    _BIT_DEPTH_RE,
    _SAMPLE_RATE_RE,
    _BITRATE_RE,
    _VBR_RE,
    _MULTI_DISC_RE,
    _DISC_WORD_RE,
    _DISC_TRACK_RE,
    _TRACK_COUNT_RE,
    *(pattern for _, pattern in _MEDIA),
)


# ---------------------------------------------------------------------------
# Value object
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedRelease:
    """What a release title claims, with no guessed fields.

    ``sample_rate`` is in kHz, matching the quality ladder's 48/96
    thresholds.  ``editions`` holds canonical tags;
    ``edition`` is the human-readable join of them.  ``title`` is an alias for
    ``album`` because a single-track release's album field is its title.
    """

    raw_title: str = ""
    artist: str | None = None
    album: str | None = None
    year: int | None = None
    editions: tuple[str, ...] = ()
    media: str | None = None
    format: str | None = None
    bitrate: int | None = None
    bitrate_mode: str | None = None
    bit_depth: int | None = None
    sample_rate: float | None = None
    disc_count: int | None = None
    disc_number: int | None = None
    track_count: int | None = None
    track_number: int | None = None
    group: str | None = None
    various_artists: bool = False
    not_music: bool = False
    quality: Quality | None = None
    confidence: float = 0.0
    warnings: tuple[str, ...] = ()

    @property
    def title(self) -> str | None:
        """The album/title field under the name a caller may expect."""
        return self.album

    @property
    def edition(self) -> str | None:
        """All edition tags as one display string, or ``None``."""
        return " / ".join(self.editions) or None

    @property
    def is_music(self) -> bool:
        return not self.not_music

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe representation for ``Release.parsed``."""
        return {
            "raw_title": self.raw_title,
            "artist": self.artist,
            "album": self.album,
            "year": self.year,
            "editions": list(self.editions),
            "media": self.media,
            "format": self.format,
            "bitrate": self.bitrate,
            "bitrate_mode": self.bitrate_mode,
            "bit_depth": self.bit_depth,
            "sample_rate": self.sample_rate,
            "disc_count": self.disc_count,
            "disc_number": self.disc_number,
            "track_count": self.track_count,
            "track_number": self.track_number,
            "group": self.group,
            "various_artists": self.various_artists,
            "not_music": self.not_music,
            "quality": None if self.quality is None else int(self.quality),
            "confidence": self.confidence,
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse_release(title: str, release: Release | None = None) -> ParsedRelease:
    """Parse ``title`` (and optionally a Torznab ``release``) without I/O.

    ``release`` contributes category hints only.  A title that says ``FLAC``
    always wins over a lossy category.  The function never raises: malformed
    or arbitrary text yields a low-confidence result with the fields it could
    not find left as ``None``.
    """
    try:
        return _parse_release(title, release)
    except Exception:
        # Last-resort safety net.  A parser failure must never abort a search;
        # the release simply ranks at the bottom.
        return ParsedRelease(
            raw_title=_coerce_title(title),
            confidence=0.0,
            warnings=("parse_error",),
        )


def classify_quality(parsed: ParsedRelease) -> Quality | None:
    """Map parsed format/specs onto the quality ladder.

    A title that names the bit depth but not the sample rate (``24BIT
    WEBFLAC``) is at least Hi-Res: depth above 16 bits can never be CD, and
    post-download probing refines the exact tier (and re-checks the ceiling).
    Leaving it unknown made the selector rank it below a known 16/44.1 FLAC
    and silently prefer the worse file.  Every other unknown spec returns
    ``None`` so the importer's probe decides.
    """
    if parsed.not_music:
        return None

    fmt = (parsed.format or "").upper()
    if fmt == "MP3":
        return Quality.LOSSY
    if fmt != "FLAC":
        return None

    depth = parsed.bit_depth
    rate = parsed.sample_rate
    if depth is None:
        return None
    if rate is None:
        return Quality.HIRES_96 if depth > 16 else None
    if rate <= 0:
        return None
    if depth == 16 and rate <= 48:
        return Quality.CD
    if depth > 16 and rate <= 96:
        return Quality.HIRES_96
    if depth > 16 and rate > 96:
        return Quality.HIRES_192
    return None


# ---------------------------------------------------------------------------
# Implementation
# ---------------------------------------------------------------------------


def _parse_release(title: str, release: Release | None) -> ParsedRelease:
    raw = _normalize_spaces(_coerce_title(title))
    if not raw and release is not None:
        raw = _normalize_spaces(_coerce_title(getattr(release, "title", "")))
    if not raw:
        return ParsedRelease(warnings=("empty_title",), confidence=0.0)

    categories = _categories_of(release)
    not_music = _is_not_music(raw, categories)

    fmt = _extract_format(raw)
    format_from_category = False
    if fmt is None and _category_lossless_hint(categories):
        # A lossless category plus no codec in the name is almost always a
        # FLAC scene release whose uploader omitted the token
        # ("Artist - Year - Album-GROUP").  Treat FLAC as the assumed codec;
        # the importer probes the bytes and rejects anything else before
        # import.  The warning keeps the assumption visible.
        fmt = "FLAC"
        format_from_category = True
    media = _extract_media(raw)
    year = _extract_year(raw)
    editions = _extract_editions(raw)
    bitrate, bitrate_mode = _extract_bitrate(raw, fmt)
    bit_depth, sample_rate = _extract_audio_specs(raw, fmt)
    hires_rate_assumed = False
    if (
        fmt == "FLAC"
        and sample_rate is None
        and (bit_depth or 0) > 16
        and _HIRES_TAG_RE.search(raw)
    ):
        # "Hi-Res ... FLAC-24Bit" with no rate.  The ladder's middle rung is
        # Hi-Res 96, so rank it there instead of treating the rate as zero
        # (which made a 24/48 release with more seeders win).  The importer
        # probes the actual rate and quality before import.
        sample_rate = 96.0
        hires_rate_assumed = True
    (
        disc_count,
        disc_number,
        track_count,
        track_number,
    ) = _extract_disc_and_track(raw)
    various_artists = _is_various_artists(raw)
    group = _extract_group(raw)
    artist, album = _split_artist_album(raw, year=year, group=group)

    parsed = ParsedRelease(
        raw_title=raw,
        artist=artist,
        album=album,
        year=year,
        editions=editions,
        media=media,
        format=fmt,
        bitrate=bitrate,
        bitrate_mode=bitrate_mode,
        bit_depth=bit_depth,
        sample_rate=sample_rate,
        disc_count=disc_count,
        disc_number=disc_number,
        track_count=track_count,
        track_number=track_number,
        group=group,
        various_artists=various_artists,
        not_music=not_music,
    )
    parsed = replace(parsed, quality=classify_quality(parsed))
    warnings = _warnings(parsed, raw)
    if format_from_category:
        warnings = (*warnings, "format_from_category")
    if hires_rate_assumed:
        warnings = (*warnings, "hires_rate_assumed_96k")
    parsed = replace(
        parsed,
        warnings=tuple(dict.fromkeys(warnings)),
        confidence=_confidence(parsed),
    )
    return parsed


def _coerce_title(title: Any) -> str:
    if isinstance(title, str):
        # Some trackers double-encode the ampersand; XML decoding leaves a
        # literal "&amp;" in the title ("808s &amp; Heartbreak").
        return html.unescape(title)
    if title is None:
        return ""
    try:
        return str(title)
    except Exception:
        return ""


def _normalize_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _categories_of(release: Release | None) -> tuple[str, ...]:
    if release is None:
        return ()
    try:
        values = getattr(release, "categories", ()) or ()
        return tuple(str(value) for value in values)
    except Exception:
        return ()


# Torznab music category codes.  3010 is MP3 and 3040 is lossless.  The code
# is only a hint when the title names no codec at all: a title that says
# "MP3" must never be promoted by a lossless category.
_MP3_CATEGORY_CODE = "3010"
_LOSSLESS_CATEGORY_CODE = "3040"


def _category_lossless_hint(categories: tuple[str, ...]) -> bool:
    """Whether the provider category says "lossless" and nothing contradicts.

    Numeric codes win when the feed supplies them; otherwise fall back to the
    category names some Jackett/Prowlarr feeds emit.
    """
    if not categories:
        return False
    codes = {value.strip() for value in categories if value.strip().isdigit()}
    if codes:
        return (
            _LOSSLESS_CATEGORY_CODE in codes
            and _MP3_CATEGORY_CODE not in codes
        )
    text = " ".join(categories).casefold()
    if "mp3" in text:
        return False
    return "lossless" in text or "flac" in text


# -- field extraction --------------------------------------------------------


def _extract_format(raw: str) -> str | None:
    for name, pattern in _FORMATS:
        if pattern.search(raw):
            return name
    return None


def _extract_media(raw: str) -> str | None:
    for name, pattern in _MEDIA:
        match = pattern.search(raw)
        if match is None:
            continue
        if name == "CD" and re.search(r"\d[\s._-]*$", raw[: match.start()]):
            # 2-CD / 2xCD are disc-count markers; they do not prove the
            # release medium is CD (and must never turn CD1 into CD).
            continue
        return name
    return None


def _extract_year(raw: str) -> int | None:
    # Parenthesised/bracketed years win; the first is the album's year even
    # when a later bracket says "2011 Remaster".
    bracket_years = []
    for match in _BRACKET_RE.finditer(raw):
        year_match = _YEAR_RE.search(match.group(1))
        if year_match:
            bracket_years.append(int(year_match.group(1)))
    if bracket_years:
        return bracket_years[0]

    # "Artist - 2019 - Album" / "Artist - Album - 2019 - GROUP": the year is
    # its own hyphen-delimited field (spaces around the hyphen).  This shape
    # carries no codec token, so the space-delimited fallback below cannot
    # prove the year is metadata; the delimiters already do.
    for match in _YEAR_RE.finditer(raw):
        if re.search(r"[-–—_.]\s*$", raw[: match.start()]) and re.match(
            r"\s*[-–—_.]", raw[match.end() :]
        ):
            return int(match.group(1))

    # Scene-style year: a separator, not merely a space, delimits it.
    for match in _YEAR_RE.finditer(raw):
        before = raw[match.start() - 1] if match.start() else ""
        after = raw[match.end()] if match.end() < len(raw) else ""
        if before in ("-", ".", "_") or after in ("-", ".", "_"):
            return int(match.group(1))

    # Space-delimited year in a title that also names technical metadata or a
    # scene group is the common "Artist - Album 2019 FLAC" /
    # "Artist - Album - 2019 - GROUP" shape.  A bare album number is left
    # alone otherwise.  A year that is the whole album title ("Taylor Swift -
    # 1989") or part of the artist name ("The 1975") is never metadata.
    if _has_technical_token(raw) or _extract_group(raw) is not None:
        for match in reversed(list(_YEAR_RE.finditer(raw))):
            if _year_is_release_metadata(raw, match):
                return int(match.group(1))
    return None


def _year_is_release_metadata(raw: str, match: re.Match[str]) -> bool:
    """Whether this year occurrence is release metadata rather than a title.

    The check runs before the year is stripped, so it can look at the segment
    the year lives in.  A year inside the leading ``Artist`` segment belongs to
    the performer's name; a year that is the entire album segment belongs to
    the album title.  Edition/bracket/technical text around it is metadata.
    """
    separator = _MUSIC_SEPARATOR_RE.search(raw)
    if separator is not None and match.start() < separator.end():
        return False

    album = raw[separator.end() :] if separator is not None else raw
    residue = _BRACKET_RE.sub(" ", album)
    residue = re.sub(rf"(?<!\d){match.group(1)}(?!\d)", " ", residue)
    residue = _strip_metadata_tail(residue, remove_year=False)
    return bool(residue.strip(" -–—_.:,"))



def _extract_editions(raw: str) -> tuple[str, ...]:
    return tuple(name for name, pattern in _EDITION_PATTERNS if pattern.search(raw))


def _extract_bitrate(raw: str, fmt: str | None) -> tuple[int | None, str | None]:
    match = _BITRATE_RE.search(raw)
    if match:
        return int(match.group(1)), None

    vbr = _VBR_RE.search(raw)
    if vbr:
        return None, f"V{vbr.group(1)}"

    # "MP3 320", "MP3 128", "MP3 192" without the kbps suffix.  Without a
    # codec, only a bracketed unambiguous number is trusted: a bare number in
    # a software version such as "x64" is not a bitrate.
    if fmt == "MP3":
        candidates = list(_BARE_NUMBER_RE.finditer(raw))
    elif fmt is None:
        candidates = []
        for group in _BRACKET_RE.finditer(raw):
            candidates.extend(_BARE_NUMBER_RE.finditer(group.group(1)))
    else:
        candidates = []
    allowed = _BARE_BITRATES if fmt == "MP3" else _UNAMBIGUOUS_BARE_BITRATES
    for candidate in candidates:
        value = int(candidate.group(1))
        if value in allowed:
            return value, None
    return None, None


def _extract_audio_specs(
    raw: str, fmt: str | None
) -> tuple[int | None, float | None]:
    bit_depth: int | None = None
    sample_rate: float | None = None

    depth_rate = None
    spaced_rate = False
    for match in _DEPTH_RATE_RE.finditer(raw):
        depth_rate = match
    if depth_rate is None and fmt == "FLAC":
        overall = None
        for match in _SPACED_DEPTH_RATE_RE.finditer(raw):
            overall = match
        depth_rate = overall
        spaced_rate = overall is not None
        if depth_rate is None:
            for match in _DOTTED_DEPTH_RATE_RE.finditer(raw):
                depth_rate = match
    if depth_rate is not None:
        bit_depth = int(depth_rate.group(1))
        sample_rate = float(depth_rate.group(2))
        if spaced_rate:
            # "24 44" is the indexer shorthand for 24-bit/44.1 kHz.  Keeping
            # the integer 44.0 would make the release lose a same-tier tie to
            # 44.1.  "[24/44]" stays 44.0, as the table's parser contract says.
            sample_rate = {44.0: 44.1, 88.0: 88.2, 176.0: 176.4}.get(
                sample_rate, sample_rate
            )
    else:
        depth_match = _BIT_DEPTH_RE.search(raw)
        if depth_match:
            bit_depth = int(depth_match.group(1))
        rate_match = _SAMPLE_RATE_RE.search(raw)
        if rate_match:
            sample_rate = float(rate_match.group(1))

    # A bare 192/96 in a bracketed FLAC spec is a sample rate.  In an MP3
    # title the same number is a bitrate, which _extract_bitrate owns.  Never
    # scan the whole title: track counts ("192 tracks"), years and album
    # numbers are not sample rates.
    if sample_rate is None and fmt == "FLAC":
        for bracket in _BRACKET_RE.finditer(raw):
            content = bracket.group(1)
            for marker in (
                _TRACK_COUNT_RE,
                _YEAR_RE,
                _MULTI_DISC_RE,
                _DISC_WORD_RE,
                _DISC_TRACK_RE,
            ):
                content = marker.sub(" ", content)
            for token in ("384", "352.8", "192", "176.4", "96", "88.2", "48", "44.1"):
                if re.search(
                    rf"(?<![\d.]){re.escape(token)}(?![\d.])", content
                ):
                    sample_rate = float(token)
                    break
            if sample_rate is not None:
                break

    if bit_depth not in (16, 24, 32):
        bit_depth = None
    if sample_rate is not None and not (8 <= sample_rate <= 768):
        sample_rate = None
    return bit_depth, sample_rate


def _extract_disc_and_track(
    raw: str,
) -> tuple[int | None, int | None, int | None, int | None]:
    disc_count: int | None = None
    disc_number: int | None = None
    track_count: int | None = None
    track_number: int | None = None

    disc_match = _DISC_WORD_RE.search(raw)
    if disc_match:
        disc_number = int(disc_match.group(1))
        if disc_match.group(2):
            disc_count = int(disc_match.group(2))

    multi_match = _MULTI_DISC_RE.search(raw)
    if multi_match:
        count = int(multi_match.group(1))
        disc_count = max(disc_count or 0, count) or None

    disc_track = _DISC_TRACK_RE.search(raw)
    if disc_track:
        if disc_number is None:
            disc_number = int(disc_track.group(1))
        if track_number is None:
            track_number = int(disc_track.group(2))

    count_match = _TRACK_COUNT_RE.search(raw)
    if count_match:
        track_count = int(count_match.group(1))

    return disc_count, disc_number, track_count, track_number


def _is_various_artists(raw: str) -> bool:
    if re.match(
        r"(?i)^\s*(?:va|v\.a\.|various artists)\s*(?:[-–—]|$)", raw
    ):
        return True
    return bool(
        re.search(r"(?i)(?<![A-Za-z0-9])various artists(?![A-Za-z0-9])", raw)
    )


def _extract_group(raw: str) -> str | None:
    """Return the scene group after a year, when one is unambiguous."""
    last: re.Match[str] | None = None
    for match in re.finditer(
        # The year is often parenthesised: "Album (2024) [FLAC] [GROUP]".
        # Let a closing bracket sit between the year and the group tokens so
        # the trailing scene group is still found and stripped.
        r"(?<!\d)(?:19\d{2}|20\d{2})(?:[\)\]\}])?(?P<after>[-._\s].*)$",
        raw,
    ):
        last = match
    if last is None:
        return None
    after = last.group("after")
    for token in reversed(re.findall(r"[A-Za-z][A-Za-z0-9]*", after)):
        if (
            2 <= len(token) <= 20
            and token.isupper()
            and token.casefold() not in _EDITIONS_CASEFOLD
            and not _INFO_FILLER_RE.fullmatch(token)
            and not _is_technical_token(token)
        ):
            return token
    # Site/uploader tags after the year are not always uppercase:
    # "[FLAC] vtwin88cube", "[FLAC 24-96]-Sc4r3cr0w", "[FLAC] 88".  Once
    # brackets, technical tokens and punctuation are gone, a single leftover
    # word is that tag; an edition word ("Remastered") is not.
    leftover = _BRACKET_RE.sub(" ", after)
    leftover = _YEAR_RE.sub(" ", leftover)
    leftover = _strip_info_tokens(leftover)
    leftover = _INFO_FILLER_RE.sub(" ", leftover)
    words = [
        word.strip(" -–—_.:,")
        for word in leftover.split()
        if re.search(r"[A-Za-z0-9]", word)
    ]
    if len(words) != 1:
        return None
    tag = words[0]
    if not (2 <= len(tag) <= 24):
        return None
    if tag.casefold() in _EDITIONS_CASEFOLD or _INFO_FILLER_RE.fullmatch(tag):
        return None
    return tag


def _is_not_music(raw: str, categories: tuple[str, ...]) -> bool:
    if (
        _VIDEO_RE.search(raw)
        or _TV_RE.search(raw)
        or _GAME_RE.search(raw)
        or _SOFTWARE_RE.search(raw)
    ):
        return True
    # A single ambiguous title word is not proof: "Mastodon - Crack the Skye"
    # and "INXS - Switch" are music.  Only let those words decide when the
    # title has neither a music-release shape nor an audio signal to defend
    # itself with.
    if _AMBIGUOUS_TITLE_RE.search(raw) and not _looks_like_music_release(raw):
        return True
    # A dotted scene name that names a video rip but no audio codec is a
    # video release.  Keeping the check conditional is what protects a music
    # release such as "Artist - Album (2019) [Blu-ray]".
    if _VIDEO_SCENE_RE.search(raw) and _extract_format(raw) is None and re.search(
        r"[._]", raw
    ):
        return True
    joined = " ".join(categories)
    if _CATEGORY_NON_MUSIC_RE.search(joined) and not _has_audio_signal(raw):
        return True
    return False


def _looks_like_music_release(raw: str) -> bool:
    """Whether ``raw`` is shaped like an audio release, not a scene rip.

    Ambiguous keywords are only decisive when this is false.  A spaced
    ``Artist - Album`` separator plus either an audio format/spec token or a
    bracketed year is the shape the parser's own documentation promises.
    """
    if _MUSIC_SEPARATOR_RE.search(raw) is None:
        return False
    return _has_audio_signal(raw) or _extract_year(raw) is not None



def _has_audio_signal(raw: str) -> bool:
    return (
        _extract_format(raw) is not None
        or _extract_media(raw) is not None
        or _DEPTH_RATE_RE.search(raw) is not None
        or _BIT_DEPTH_RE.search(raw) is not None
        or _SAMPLE_RATE_RE.search(raw) is not None
        or _BITRATE_RE.search(raw) is not None
        or _VBR_RE.search(raw) is not None
    )


# -- artist/album split ------------------------------------------------------


def _split_artist_album(
    raw: str, *, year: int | None, group: str | None
) -> tuple[str | None, str | None]:
    core = _remove_info_brackets(raw)
    core = _clean_piece(core)
    if not core:
        return None, None

    release_type = bool(_RELEASE_TYPE_ALBUM.search(core))

    if _looks_scene(core):
        scene = _parse_scene(core)
        if scene is not None:
            return scene

    if group:
        # Remove the group together with the brackets that only held it:
        # "(2024) [FLAC] [GROUP]" must not become "Album [ ]".  Do this before
        # splitting so a group name can never leak into the artist or album.
        core = re.sub(
            r"[\(\[]\s*" + re.escape(group) + r"\s*[\)\]]", " ", core
        )
        core = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(group)}(?![A-Za-z0-9])", " ", core
        )
        core = _clean_piece(core)
        if not core:
            return None, None

    # Split before stripping technical tokens: the words in the artist and
    # album segments are names ("Digital Underground", "12 Songs", "Web of
    # Lies", "Live", "Vinyl"), not release metadata.  Only trailing technical
    # context is removed from each segment afterwards.
    separator = _MUSIC_SEPARATOR_RE.search(core)
    if separator:
        artist = _clean_piece(core[: separator.start()])
        album_text = core[separator.end() :]
        if release_type:
            album_text = re.sub(r"(?i)\s+albums?\s*$", "", album_text)
        album = _clean_piece(
            _strip_metadata_tail(album_text, year=year, remove_year=True)
        )
        album = _strip_scene_tail_tag(album)
        album = _strip_album_noise(album, raw)
        return artist, album

    # No reliable performer separator: keep the whole string as the album
    # rather than inventing an artist.
    album_text = core
    if release_type:
        album_text = re.sub(r"(?i)\s+albums?\s*$", "", album_text)
    album = _clean_piece(
        _strip_metadata_tail(album_text, year=year, remove_year=True)
    )
    album = _strip_scene_tail_tag(album)
    album = _strip_album_noise(album, raw)
    return None, album


# Technical tokens that may trail an album name.  They are only stripped when
# they sit at the end and leave a name behind.
_TRAILING_INFO_PATTERNS: tuple[re.Pattern[str], ...] = (
    *(pattern for _, pattern in _FORMATS),
    _DEPTH_RATE_RE,
    _SPACED_DEPTH_RATE_RE,
    _BIT_DEPTH_RE,
    _SAMPLE_RATE_RE,
    _BITRATE_RE,
    _VBR_RE,
    _MULTI_DISC_RE,
    _DISC_WORD_RE,
    _DISC_TRACK_RE,
    _TRACK_COUNT_RE,
    *(pattern for _, pattern in _MEDIA),
)

# A bare edition word can be an album title ("Live", "Mono", "Score").  Only a
# clearly qualified edition phrase is stripped from an unbracketed album tail.
_AMBIGUOUS_TRAILING_EDITIONS = frozenset(
    {
        "live",
        "mono",
        "stereo",
        "bootleg",
        "demo",
        "demos",
        "instrumental",
        "instrumentals",
        "karaoke",
        "soundtrack",
        "ost",
        "score",
        "scores",
    }
)


def _strip_metadata_tail(
    text: str,
    *,
    year: int | None = None,
    remove_year: bool = False,
    strip_editions: bool = True,
) -> str:
    """Strip release metadata from the trailing context of a name.

    Unlike :func:`_strip_info_tokens`, words inside the name are not removed:
    the artist and album have already been split out, and "12 Songs" or
    "Web of Lies" must survive intact.
    """

    cleaned = text
    if remove_year and year is not None:
        candidate = re.sub(rf"(?<!\d){year}(?!\d)", " ", cleaned)
        # Never erase a title that *is* the year ("Album 1984").
        if candidate.strip(" -–—_.:,"):
            cleaned = candidate

    for _ in range(64):
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—_.:,")
        if not cleaned:
            break
        stripped = _strip_one_trailing_info(cleaned)
        if stripped != cleaned:
            cleaned = stripped
            continue
        if strip_editions:
            edition = _EDITION_TAIL_RE.search(cleaned)
            if edition is not None and edition.end() == len(cleaned):
                phrase = re.sub(
                    r"[^a-z0-9']+", " ", edition.group(0).casefold()
                ).strip()
                remainder = cleaned[: edition.start()].strip(" -–—_.:,")
                if remainder and phrase not in _AMBIGUOUS_TRAILING_EDITIONS:
                    cleaned = remainder
                    continue
        break
    return cleaned.strip(" -–—_.:,")


def _strip_one_trailing_info(text: str) -> str:
    for pattern in _TRAILING_INFO_PATTERNS:
        for match in pattern.finditer(text):
            if match.end() != len(text) or match.start() == match.end():
                continue
            remainder = text[: match.start()].strip(" -–—_.:,")
            if remainder:
                return remainder
    return text


def _looks_scene(text: str) -> bool:
    if re.search(r"\s+-\s+|\s*[–—]\s*", text):
        return False
    if re.search(r"[-._](?:19|20)\d{2}(?=$|[-._\s])", text):
        return True
    if _has_technical_token(text) and re.search(
        r"[._]|[A-Za-z0-9]-[A-Za-z0-9]", text
    ):
        return True
    return False


def _parse_scene(core: str) -> tuple[str | None, str | None] | None:
    protected = core
    for pattern in _SCENE_REMOVE_PATTERNS:
        protected = pattern.sub(" ", protected)
    parts = [
        part
        for part in _scene_tokens(protected)
        if part and not _is_technical_token(part)
    ]
    if not parts:
        return None

    year_index = next(
        (index for index, part in enumerate(parts) if _is_year_token(part)), None
    )
    if year_index is None:
        head = parts
    else:
        head = parts[:year_index]
    if not head:
        return None
    if len(head) == 1 and " " in head[0]:
        # Dots/underscores inside one hyphen-delimited field are usually the
        # artist/album boundary: "Artist.Album-2019" -> "Artist", "Album".
        first, rest = head[0].split(" ", 1)
        head = [first, rest]

    artist = _clean_piece(head[0])
    album = _clean_piece(" ".join(head[1:])) if len(head) > 1 else None
    if album:
        album = _clean_piece(_strip_info_tokens(album))
    return artist, album


def _scene_tokens(text: str) -> list[str]:
    """Tokenise a scene name without losing spaces inside a field.

    When a hyphen delimits the year, hyphens are the field separators and
    dots/underscores inside a field are word separators:
    ``Daft_Punk-Discovery-2001-GROUP`` -> ``Daft Punk`` / ``Discovery``.
    Otherwise every scene separator is a boundary.
    """
    if re.search(r"-(?:19|20)\d{2}(?=$|[-._\s])", text):
        fields = [
            re.sub(r"[._]+", " ", field).strip()
            for field in re.split(r"-", text)
        ]
        return [field for field in fields if field]
    return [part for part in re.split(r"[\s._\-–—]+", text) if part]


def _is_year_token(token: str) -> bool:
    return bool(re.fullmatch(r"(?:19|20)\d{2}", token))


# "…[FLAC 24-192][marmalin]" / "…[PMEDIA][GROUP]": the bracket directly after
# another bracket and at the end of the name is an uploader tag, not a title.
_ADJACENT_UPLOADER_BRACKET_RE = re.compile(
    r"^(?P<base>.*[\)\]])\s*[\(\[](?P<tag>[A-Za-z][A-Za-z0-9]{3,23})[\)\]]\s*$"
)


def _strip_uploader_bracket(text: str) -> str:
    match = _ADJACENT_UPLOADER_BRACKET_RE.match(text)
    if match is None:
        return text
    tag = match.group("tag")
    if tag.casefold() in _EDITIONS_CASEFOLD:
        return text
    if _INFO_FILLER_RE.fullmatch(tag):
        return text
    return match.group("base")


def _remove_info_brackets(raw: str) -> str:
    text = _strip_unclosed_info_tail(_strip_uploader_bracket(raw))
    for _ in range(4):
        updated = _BRACKET_RE.sub(
            lambda match: " " if _bracket_is_info(match.group(1)) else match.group(0),
            text,
        )
        if updated == text:
            break
        text = updated
    return text


def _strip_unclosed_info_tail(text: str) -> str:
    """Drop a trailing unclosed bracket that only carries release metadata.

    Indexers truncate long names, leaving ``(tracks+cue ...`` without its
    closing parenthesis.  ``_BRACKET_RE`` cannot remove an unbalanced group,
    so its words used to leak into the album title and make an otherwise
    exact FLAC album pack unmatchable.
    """

    stack: list[tuple[str, int]] = []
    closing = {")": "(", "]": "[", "}": "{"}
    for index, char in enumerate(text):
        if char in "([{":
            stack.append((char, index))
        elif char in closing:
            if stack and stack[-1][0] == closing[char]:
                stack.pop()
    if not stack:
        return text
    opener, index = stack[0]
    tail = text[index + 1 :]
    if _bracket_is_info(tail) or _has_technical_token(tail):
        return text[:index]
    return text


def _bracket_is_info(content: str) -> bool:
    # A bracket that carries a codec/spec/media token is release metadata even
    # when it also holds a word we do not model ("[German Vinyl 24 192 FLAC]",
    # "[HDTracks 24-48 FLAC]").  Without this the stray words stay in the
    # album title and the release fails the album gate.
    if _has_technical_token(content):
        return True
    text = _YEAR_RE.sub(" ", content)
    text = _strip_info_tokens(text)
    text = _INFO_FILLER_RE.sub(" ", text)
    text = re.sub(r"\d+(?:st|nd|rd|th)", " ", text, flags=re.IGNORECASE)
    # A bracket that is only a bare bitrate, e.g. [320], is metadata too.
    if text.strip() and re.fullmatch(
        r"[\s._-]*(?:320|256|224|192|160|128|112|96|80|64|48|40|32)[\s._-]*",
        text,
    ):
        return True
    return not re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _strip_info_tokens(
    text: str,
    *,
    year: int | None = None,
    remove_year: bool = False,
    strip_editions: bool = True,
) -> str:
    cleaned = text
    for _, pattern in _FORMATS:
        cleaned = pattern.sub(" ", cleaned)
    cleaned = _DEPTH_RATE_RE.sub(" ", cleaned)
    cleaned = _BIT_DEPTH_RE.sub(" ", cleaned)
    cleaned = _SAMPLE_RATE_RE.sub(" ", cleaned)
    cleaned = _BITRATE_RE.sub(" ", cleaned)
    cleaned = _VBR_RE.sub(" ", cleaned)
    cleaned = _MULTI_DISC_RE.sub(" ", cleaned)
    cleaned = _DISC_WORD_RE.sub(" ", cleaned)
    cleaned = _DISC_TRACK_RE.sub(" ", cleaned)
    cleaned = _TRACK_COUNT_RE.sub(" ", cleaned)
    for _, pattern in _MEDIA:
        cleaned = pattern.sub(" ", cleaned)

    if remove_year and year is not None:
        candidate = re.sub(rf"(?<!\d){year}(?!\d)", " ", cleaned)
        # Never erase a title that *is* the year ("Album 1984").
        if candidate.strip(" -–—_.:,"):
            cleaned = candidate

    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"\s*[-–—]\s*$", "", cleaned)
    cleaned = cleaned.strip(" -–—_.:,")
    if strip_editions:
        cleaned = _strip_edition_tail(cleaned)
    return cleaned


def _strip_edition_tail(text: str) -> str:
    cleaned = text
    for _ in range(4):
        updated = _EDITION_TAIL_RE.sub("", cleaned)
        updated = updated.strip(" -–—_.:,")
        if updated == cleaned:
            break
        cleaned = updated
        if not cleaned:
            break
    return cleaned


#: Words that indexers append after the format bracket to describe the
#: release's genre.  They are not part of the album title.  A tail is only
#: removed when *every* word is in this set, so "Part II" or "Live at Wembley"
#: survive unchanged.
_GENRE_WORDS = frozenset(
    {
        "acoustic", "alternative", "ambient", "black", "blues", "classical",
        "country", "death", "doom", "electronic", "folk", "funk", "gothic",
        "grindcore", "hard", "hardcore", "heavy", "hip", "hop", "indie",
        "industrial", "jazz", "melodic", "metal", "metalcore", "nu", "pop",
        "power", "prog", "progressive", "punk", "rap", "rnb", "rock", "r&b",
        "soul", "speed", "symphonic", "thrash", "trip",
    }
)


def _strip_album_noise(album: str | None, raw: str) -> str | None:
    """Drop bracket/genre noise that indexers append after an album name.

    Two common shapes:

    * ``Artist - Album (2019 FLAC) Gothic Metal`` — the genre is outside the
      info bracket but the album parser keeps it.
    * ``Artist Album [Label CAT 911] (2020)`` — a label/catalogue bracket has
      no album words, so the info-bracket stripper leaves it behind.

    Both made a correct release fail the album-title gate.  Only tails that
    are unambiguously noise (all genre words, or a bracket with a catalogue
    number / all-caps label) are removed.
    """

    if not album:
        return album

    # Genre tail after the last year/format bracket.
    tail = re.search(r"[\)\]]\s+([A-Za-z][A-Za-z0-9 &/'_-]{1,40})$", raw)
    if tail is not None:
        words = [
            word
            for word in re.split(r"[^A-Za-z0-9]+", tail.group(1).casefold())
            if word
        ]
        if words and all(word in _GENRE_WORDS for word in words):
            pattern = r"(?i)(?:[\s._-]+" + r"[\s._-]+".join(
                re.escape(word) for word in tail.group(1).split()
            ) + r")$"
            album = re.sub(pattern, "", album)

    # Catalogue/label bracket immediately before a final year bracket.
    label = re.search(r"\[([^\]]+)\]\s*\((?:19|20)\d{2}\)\s*$", raw)
    if (
        label is not None
        and album.rstrip().endswith("]")
        and (
            re.search(r"\d", label.group(1))
            or label.group(1).upper() == label.group(1)
        )
    ):
        album = album[: album.rfind("[")]

    return _clean_piece(album) or album


# "808s & Heartbreak-PatruDoi": a hyphenated mixed-case tail after a
# multi-word album is the uploader tag, not part of the album name.  The
# leading album must contain a space so a one-word compound
# ("Spider-Man", "Part-II") is left alone.
_SCENE_TAIL_TAG_RE = re.compile(
    r"^(?P<album>.+?\s.*?)-(?P<tag>[A-Za-z][A-Za-z0-9]{3,23})$"
)


def _strip_scene_tail_tag(album: str | None) -> str | None:
    if not album:
        return album
    match = _SCENE_TAIL_TAG_RE.match(album)
    if match is None:
        return album
    tag = match.group("tag")
    if tag.isupper():
        # ALL-CAPS scene groups are already peeled off as the explicit group;
        # an all-caps tail here is more likely part of a compound title.
        return album
    if tag.casefold() in _EDITIONS_CASEFOLD:
        return album
    if _INFO_FILLER_RE.fullmatch(tag) or _is_technical_token(tag):
        return album
    return _clean_piece(match.group("album")) or album


def _clean_piece(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = re.sub(r"\s+", " ", text).strip()
    # Decoration left behind by a scene group tag ("Album [GROUP] ⭐️") is
    # never part of the name.  Emoji carry no matching signal either.
    cleaned = re.sub(r"[\(\[\{]\s*[\)\]\}]", " ", cleaned)
    cleaned = _EMOJI_RE.sub(" ", cleaned)
    # Keep balanced groups intact: "1989 (Taylor's Version)" is an album
    # title, not stray punctuation.  Only unmatched brackets are erased.
    if not _brackets_balanced(cleaned):
        cleaned = re.sub(r"[\(\)\[\]\{\}]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.strip(" -–—_.:,;")
    return cleaned or None


def _brackets_balanced(text: str) -> bool:
    stack: list[str] = []
    closing = {")": "(", "]": "[", "}": "{"}
    for char in text:
        if char in "([{":
            stack.append(char)
        elif char in closing:
            if not stack or stack.pop() != closing[char]:
                return False
    return not stack



def _has_technical_token(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SCENE_REMOVE_PATTERNS)


def _is_technical_token(token: str) -> bool:
    stripped = _strip_info_tokens(token, strip_editions=False)
    if stripped != token.strip(" -–—_.:,"):
        return True
    # A bare LAME bitrate/sample number is metadata in a scene token stream.
    if token.isdigit() and int(token) in _BARE_BITRATES:
        return True
    return not stripped


# -- quality/warnings/confidence --------------------------------------------


def _warnings(parsed: ParsedRelease, raw: str) -> tuple[str, ...]:
    warnings: list[str] = []
    if parsed.not_music:
        warnings.append("not_music")
    else:
        if parsed.format is None:
            warnings.append("unknown_format")
            # The ticket's quality mapping says every non-FLAC/MP3 release is
            # unsupported; a title with no codec is the extreme case.
            warnings.append("unsupported_format")
        elif parsed.format in _UNSUPPORTED_FORMATS:
            warnings.append("unsupported_format")
        elif parsed.format == "FLAC":
            if parsed.bit_depth is None or parsed.sample_rate is None:
                warnings.append("unknown_flac_spec")
            elif parsed.quality is None:
                warnings.append("non_standard_flac_spec")

    if parsed.format == "MP3":
        if parsed.bitrate is not None and parsed.bitrate <= 128:
            warnings.append("low_bitrate")
        elif parsed.bitrate_mode in {"V2", "V3", "V4", "V5", "V6", "V7", "V8", "V9"}:
            warnings.append("low_bitrate")

    if _ambiguous_bare_rate(raw, parsed.format):
        warnings.append("ambiguous_bitrate_or_sample_rate")

    return tuple(dict.fromkeys(warnings))


def _ambiguous_bare_rate(raw: str, fmt: str | None) -> bool:
    if fmt is not None:
        return False
    if (
        _SAMPLE_RATE_RE.search(raw)
        or _DEPTH_RATE_RE.search(raw)
        or _BITRATE_RE.search(raw)
        or _VBR_RE.search(raw)
    ):
        return False
    return bool(re.search(r"(?<![\d.])(?:96|192)(?![\d.])", raw))


def _confidence(parsed: ParsedRelease) -> float:
    if parsed.not_music:
        return 0.1
    score = 0.2
    if parsed.artist:
        score += 0.2
    if parsed.album:
        score += 0.15
    if parsed.year is not None:
        score += 0.1
    if parsed.format:
        score += 0.15
    if parsed.quality is not None:
        score += 0.15
    if (
        parsed.bit_depth is not None
        or parsed.sample_rate is not None
        or parsed.bitrate is not None
    ):
        score += 0.05
    return round(min(score, 0.99), 2)
