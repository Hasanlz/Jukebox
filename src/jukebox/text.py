"""Unicode-aware text helpers shared by metadata and torrent matching.

These lived in ``match/live.py`` while the matcher was the only consumer.
They are neutral now: intake adapters and the torrent release matcher need
the same folding, title cleaning, similarity and duration rules, and the
old matcher must keep behaving identically until ticket 15 removes it.
"""

import difflib
import re
import unicodedata

DURATION_EXACT = 2
DURATION_CLOSE = 5

# Release noise that streaming catalogs append to titles but other catalogs
# usually don't carry: remasters, editions, versions, "from the ...
# soundtrack" tails, featuring credits. Stripped from both sides before
# comparing titles and building search queries, so "Hey You - 2011
# Remastered Version" can match "Hey You".
_BRACKET_NOISE = re.compile(
    r"[([{][^)\]}]*"
    r"\b(?:remaster\w*|reissue\w*|deluxe|anniversar\w*|expanded|edition"
    r"|explicit|mono|stereo|version|edit(?:ed)?|session|reimagin\w*|from the)\b"
    r"[^)\]}]*[)\]}]",
    re.IGNORECASE,
)
_TAIL_NOISE = re.compile(
    r"\s+-\s+[^-]*"
    r"\b(?:remaster\w*|reissue\w*|edition|version|edit(?:ed)?|session"
    r"|reimagin\w*|from the)\b"
    r"[^-]*$",
    re.IGNORECASE,
)
_FEAT_NOISE = re.compile(
    r"[([{]\s*(?:feat|ft|featuring|with)\b[^)\]}]*[)\]}]"
    r"|\s+(?:feat|featuring)\b[^()]*$"
    r"|\s+-\s+(?:feat|ft|featuring|with)\b[^()]*$",
    re.IGNORECASE,
)

# Soundtrack wording Spotify puts in the album name and Qobuz usually leaves
# off: "La La Land (Original Motion Picture Soundtrack)" and "La La Land" name
# the same release. Kept separate from the title noise, which must not widen
# album matching everywhere.
_ALBUM_NOISE = re.compile(
    r"[([{][^)\]}]*"
    r"\b(?:original motion picture|motion picture|soundtrack|ost"
    r"|hi[\s._-]?res(?:olution)?|high[\s._-]+resolution)\b"
    r"[^)\]}]*[)\]}]",
    re.IGNORECASE,
)

# Scene naming appends the uploader in curly braces ("... {The.Pheonix}").
# Braces never carry album identity, so the tag is noise wherever it sits.
_ALBUM_BRACE_NOISE = re.compile(r"\{[^}]*\}")

# Release format decoration that sometimes leaks into an album tag or a
# filename-derived album ("Album [24Bit/192kHz]", "Album (FLAC)",
# "Album (MORA Hi Res)").  Only brackets that name a technical format are
# removed, so edition brackets like "(Deluxe Edition)" stay part of the
# source release's identity.
_ALBUM_FORMAT_NOISE = re.compile(
    r"(?:[([{][^)\]}]*"
    r"(?:"
    r"(?<![A-Za-z0-9])(?:flac|alac|wav|ape|mp3|ogg|aac|opus|wma|dsd"
    r"|hi[\s._-]?res(?:olution)?|high[\s._-]?resolution"
    r"|web[\s._-]?dl|lossless|(?:cd|vinyl)[\s._-]?rip)(?![A-Za-z0-9])"
    r"|\b\d{1,2}\s*[-\s]?\s*(?:bit|bits)\b"
    r"|\b\d{2,3}(?:\.\d+)?\s*k?hz\b"
    r"|\b\d{1,2}\s*[/\-x×]\s*\d{2,3}(?:\.\d+)?\b"
    r")[^)\]}]*[)\]}]"
    r"|[\[(]\s*(?:web|vinyl|cd|lossless)\s*[\])])",
    re.IGNORECASE,
)


def normalize(text: str | None) -> str:
    """Fold case, accents and punctuation so two spellings can compare."""
    if text is None:
        return ""
    # "808s & Heartbreak" and "808s and Heartbreak" are the same album.
    decomposed = unicodedata.normalize(
        "NFKD", text.casefold().replace("&", " and ")
    )
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    # Keep letters and digits from every script, not only ASCII.  Deciding
    # by whether an ASCII-only projection is empty used to throw away whole
    # non-Latin titles as soon as they carried a digit ("東京 2020" became
    # "2020" and matched every other year-bearing foreign title).
    normalized = "".join(ch if ch.isalnum() else " " for ch in stripped)
    return re.sub(r"\s+", " ", normalized).strip()


def clean_title(title: str) -> str:
    """Drop release noise and featuring credits from a track title."""
    cleaned = _BRACKET_NOISE.sub(" ", title)
    cleaned = _TAIL_NOISE.sub(" ", cleaned)
    cleaned = _FEAT_NOISE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_album(album: str | None) -> str:
    """Album name without its soundtrack wording or uploader brace tag."""
    if album is None:
        return ""
    cleaned = _ALBUM_BRACE_NOISE.sub(" ", _ALBUM_NOISE.sub(" ", album))
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_album_tag(album: str | None) -> str:
    """Album name safe to write into a file's tags.

    Strips uploader braces and technical format suffixes, but keeps edition
    and soundtrack wording because it identifies the release the audio came
    from (the importer deliberately preserves the source release's album
    identity when it differs from the platform's album).
    """
    if album is None:
        return ""
    cleaned = _ALBUM_BRACE_NOISE.sub(" ", _ALBUM_FORMAT_NOISE.sub(" ", album))
    return re.sub(r"\s+", " ", cleaned).strip()


def similarity(left: str | None, right: str | None) -> float:
    a, b = normalize(left), normalize(right)
    if not a or not b:
        # an empty (normalized) side carries no signal: calling it a 100%
        # match — which difflib would — is how foreign-script tracks used
        # to match random candidates
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def duration_score(left: int | None, right: int | None) -> float:
    if left is None or right is None:
        return 0.5
    difference = abs(left - right)
    if difference <= DURATION_EXACT:
        return 1.0
    if difference <= DURATION_CLOSE:
        return 0.6
    return 0.0
