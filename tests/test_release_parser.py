"""Table-driven tests for the release-name parser and quality classifier.

Every case is a pure string in, value object out.  The table covers the rows
in ticket 08 (formats, bit depth/rate, bitrate, media, editions, years,
Various Artists, multi-disc, non-Latin, scene names, non-audio releases) plus
the negative cases the ticket explicitly calls out.
"""

import pytest

from jukebox.domain import Album, Quality, Release
from jukebox.torrent._match import choose
from jukebox.torrent._release import (
    ParsedRelease,
    classify_quality,
    parse_release,
)

BAIL = object()


def parse(title, **release_kwargs):
    return parse_release(title, Release(title=title, **release_kwargs))


def check(parsed, expected):
    for field, wanted in expected.items():
        got = getattr(parsed, field)
        if field == "warnings":
            for warning in wanted:
                assert warning in got, (
                    f"{parsed.raw_title!r}: expected warning {warning!r} "
                    f"in {got!r}"
                )
        else:
            assert got == wanted, (
                f"{parsed.raw_title!r}: expected {field}={wanted!r}, got {got!r}"
            )


# ---------------------------------------------------------------------------
# Main table: title -> a subset of fields that must match exactly.
# ---------------------------------------------------------------------------

CASES = [
    # -- FLAC depth / sample rate and the quality ladder -------------------
    (
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 16/44.1]",
        dict(
            artist="Pink Floyd",
            album="The Dark Side of the Moon",
            year=1973,
            format="FLAC",
            bit_depth=16,
            sample_rate=44.1,
            media=None,
            quality=Quality.CD,
        ),
    ),
    (
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 24/96]",
        dict(format="FLAC", bit_depth=24, sample_rate=96.0, quality=Quality.HIRES_96),
    ),
    (
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 24-192]",
        dict(format="FLAC", bit_depth=24, sample_rate=192.0, quality=Quality.HIRES_192),
    ),
    (
        # LimeTorrents writes "WEBFLAC" as one word.  It is FLAC, not an
        # unsupported format, and the 24-bit depth proves Hi-Res even without
        # a sample rate.
        "Miley Cyrus Plastic Hearts 24BIT WEBFLAC 2020 MenInFlac",
        dict(
            artist=None,
            album="Miley Cyrus Plastic Hearts",
            year=2020,
            format="FLAC",
            bit_depth=24,
            sample_rate=None,
            quality=Quality.HIRES_96,
            warnings=("unknown_flac_spec",),
        ),
    ),
    (
        "Artist - Album (2020) [WEBFLAC 24BIT]",
        dict(
            artist="Artist",
            album="Album",
            year=2020,
            format="FLAC",
            bit_depth=24,
            quality=Quality.HIRES_96,
        ),
    ),
    (
        "Artist - Album (2020) WEB-FLAC",
        dict(artist="Artist", album="Album", year=2020, format="FLAC"),
    ),
    (
        "Adele - 25 (2015) [FLAC 24/44.1]",
        dict(bit_depth=24, sample_rate=44.1, quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [24/44] [FLAC]",
        dict(bit_depth=24, sample_rate=44.0, quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [FLAC 24/48]",
        dict(bit_depth=24, sample_rate=48.0, quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [FLAC 16-44]",
        dict(bit_depth=16, sample_rate=44.0, quality=Quality.CD),
    ),
    (
        "Adele - 25 (2015) [FLAC 16/48]",
        dict(bit_depth=16, sample_rate=48.0, quality=Quality.CD),
    ),
    (
        "Adele - 25 (2015) [FLAC 32/192]",
        dict(bit_depth=32, sample_rate=192.0, quality=Quality.HIRES_192),
    ),
    (
        "Adele - 25 (2015) [FLAC 24bit-192kHz]",
        dict(bit_depth=24, sample_rate=192.0, quality=Quality.HIRES_192),
    ),
    (
        "Adele - 25 (2015) [24bit-192kHz FLAC]",
        dict(bit_depth=24, sample_rate=192.0, quality=Quality.HIRES_192),
    ),
    (
        "Adele - 25 (2015) [FLAC 96kHz 24bit]",
        dict(bit_depth=24, sample_rate=96.0, quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [FLAC 24bit 192]",
        dict(bit_depth=24, sample_rate=192.0, quality=Quality.HIRES_192),
    ),
    (
        "Adele - 25 (2015) [FLAC 24bit 96]",
        dict(bit_depth=24, sample_rate=96.0, quality=Quality.HIRES_96),
    ),
    # Unknown or incomplete FLAC specs must never be guessed.
    (
        "Adele - 25 (2015) [FLAC]",
        dict(
            format="FLAC",
            bit_depth=None,
            sample_rate=None,
            quality=None,
            warnings=("unknown_flac_spec",),
        ),
    ),
    (
        "Adele - 25 (2015) [FLAC 24bit]",
        dict(
            format="FLAC",
            bit_depth=24,
            sample_rate=None,
            quality=Quality.HIRES_96,
            warnings=("unknown_flac_spec",),
        ),
    ),
    (
        "Adele - 25 (2015) [FLAC 96kHz]",
        dict(
            format="FLAC",
            bit_depth=None,
            sample_rate=96.0,
            quality=None,
            warnings=("unknown_flac_spec",),
        ),
    ),
    (
        "Adele - 25 (2015) [FLAC 44.1kHz]",
        dict(bit_depth=None, sample_rate=44.1, quality=None),
    ),
    (
        "Adele - 25 (2015) [FLAC 192]",
        dict(bit_depth=None, sample_rate=192.0, quality=None),
    ),
    (
        "Adele - 25 (2015) [FLAC 16/96]",
        dict(
            bit_depth=16,
            sample_rate=96.0,
            quality=None,
            warnings=("non_standard_flac_spec",),
        ),
    ),
    # -- MP3 and bitrates -------------------------------------------------
    (
        "Daft Punk - Discovery (2001) [MP3 320]",
        dict(format="MP3", bitrate=320, quality=Quality.LOSSY),
    ),
    (
        "Daft Punk - Discovery (2001) [MP3 128]",
        dict(
            format="MP3",
            bitrate=128,
            quality=Quality.LOSSY,
            warnings=("low_bitrate",),
        ),
    ),
    (
        "Daft Punk - Discovery (2001) [MP3 192]",
        dict(format="MP3", bitrate=192, quality=Quality.LOSSY),
    ),
    (
        "Daft Punk - Discovery (2001) [MP3 V0]",
        dict(
            format="MP3",
            bitrate=None,
            bitrate_mode="V0",
            quality=Quality.LOSSY,
        ),
    ),
    (
        "Daft Punk - Discovery (2001) [MP3 V2]",
        dict(
            format="MP3",
            bitrate_mode="V2",
            quality=Quality.LOSSY,
            warnings=("low_bitrate",),
        ),
    ),
    (
        "Daft Punk - Discovery (2001) [MP3 320kbps]",
        dict(format="MP3", bitrate=320, quality=Quality.LOSSY),
    ),
    (
        "Daft Punk - Discovery (2001) [MP3 128kbps]",
        dict(format="MP3", bitrate=128, quality=Quality.LOSSY),
    ),
    # A bare bitrate with no codec is parsed but cannot become a tier.
    (
        "Daft Punk - Discovery (2001) [320kbps]",
        dict(
            format=None,
            bitrate=320,
            quality=None,
            warnings=("unknown_format",),
        ),
    ),
    (
        "Daft Punk - Discovery (2001) [320]",
        dict(format=None, bitrate=320, quality=None),
    ),
    (
        "Daft Punk - Discovery (2001) [128]",
        dict(format=None, bitrate=128, quality=None),
    ),
    (
        "Daft Punk - Discovery (2001) [V0]",
        dict(format=None, bitrate_mode="V0", quality=None),
    ),
    # -- media ------------------------------------------------------------
    (
        "Adele - 25 (2015) [CD] [FLAC 16-44]",
        dict(media="CD", format="FLAC", bit_depth=16, quality=Quality.CD),
    ),
    (
        "Adele - 25 (2015) [WEB] [FLAC 24/48]",
        dict(media="WEB", bit_depth=24, quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [WEB-DL] [FLAC 24-96]",
        dict(media="WEB-DL", quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [Vinyl] [FLAC 24/96]",
        dict(media="Vinyl", quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [CDR] [FLAC]",
        dict(media="CDR", format="FLAC", quality=None),
    ),
    (
        "Adele - 25 (2015) [DVD] [FLAC 16/48]",
        dict(media="DVD", quality=Quality.CD),
    ),
    (
        "Adele - 25 (2015) [SACD] [FLAC]",
        dict(media="SACD", format="FLAC", quality=None),
    ),
    (
        "Adele - 25 (2015) [Blu-ray] [FLAC 24/192]",
        dict(media="Blu-ray", quality=Quality.HIRES_192),
    ),
    (
        "Adele - 25 (2015) [Digital] [FLAC 16/44.1]",
        dict(media="Digital", quality=Quality.CD),
    ),
    (
        "Adele - 25 (2015) [BluRay FLAC 24/96]",
        dict(media="Blu-ray", quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [SACD FLAC 24/96]",
        dict(media="SACD", quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [DVD-Audio FLAC 24/96]",
        dict(media="DVD", quality=Quality.HIRES_96),
    ),
    # -- other formats are recognised but unsupported ---------------------
    (
        "Adele - 25 (2015) [ALAC 16/44.1]",
        dict(
            format="ALAC",
            bit_depth=16,
            sample_rate=44.1,
            quality=None,
            warnings=("unsupported_format",),
        ),
    ),
    (
        "Adele - 25 (2015) [M4A 320]",
        dict(format="M4A", quality=None, warnings=("unsupported_format",)),
    ),
    (
        "Adele - 25 (2015) [WAV 24/96]",
        dict(format="WAV", bit_depth=24, quality=None),
    ),
    (
        "Adele - 25 (2015) [APE 16/44.1]",
        dict(format="APE", bit_depth=16, quality=None),
    ),
    (
        "Adele - 25 (2015) [OGG 320kbps]",
        dict(
            format="OGG",
            bitrate=320,
            quality=None,
            warnings=("unsupported_format",),
        ),
    ),
    (
        "Adele - 25 (2015) [AAC 256kbps]",
        dict(format="AAC", bitrate=256, quality=None),
    ),
    (
        "Adele - 25 (2015) [OPUS 128kbps]",
        dict(format="OPUS", bitrate=128, quality=None),
    ),
    # -- editions ---------------------------------------------------------
    (
        "Adele - 25 (2015) [Deluxe Edition] [FLAC 24/96]",
        dict(album="25", editions=("Deluxe",), quality=Quality.HIRES_96),
    ),
    (
        "Adele - 25 (2015) [Super Deluxe Edition] [FLAC 24/192]",
        dict(album="25", editions=("Deluxe",), quality=Quality.HIRES_192),
    ),
    (
        "Adele - 25 (2015) [Expanded Edition] [FLAC 16/44.1]",
        dict(editions=("Expanded",)),
    ),
    (
        "Adele - 25 (2015) [Remastered] [FLAC 24/96]",
        dict(editions=("Remastered",)),
    ),
    (
        "Adele - 25 (2015) [25th Anniversary Edition] [FLAC 24/96]",
        dict(editions=("Anniversary",)),
    ),
    (
        "Adele - 25 (2015) [Mono] [FLAC 16/44.1]",
        dict(editions=("Mono",)),
    ),
    (
        "Adele - 25 (2015) [Stereo] [FLAC 16/44.1]",
        dict(editions=("Stereo",)),
    ),
    (
        "Adele - 25 (Live) (2015) [FLAC 16/44.1]",
        dict(album="25", editions=("Live",)),
    ),
    (
        "Adele - 25 (2015) [Bootleg] [FLAC]",
        dict(editions=("Bootleg",)),
    ),
    (
        "Adele - 25 (2015) [Demo] [MP3 320]",
        dict(editions=("Demo",), quality=Quality.LOSSY),
    ),
    (
        "Adele - 25 (2015) [Instrumental] [FLAC 16/44.1]",
        dict(editions=("Instrumental",)),
    ),
    (
        "Adele - 25 (2015) [Karaoke] [MP3 320]",
        dict(editions=("Karaoke",), quality=Quality.LOSSY),
    ),
    (
        "Adele - 25 (2015) [OST] [FLAC 16/44.1]",
        dict(editions=("Soundtrack",)),
    ),
    (
        "Adele - 25 (2015) [Soundtrack] [FLAC 16/44.1]",
        dict(editions=("Soundtrack",)),
    ),
    (
        "Adele - 25 (2015) [Score] [FLAC 24/96]",
        dict(editions=("Score",)),
    ),
    (
        "The Beatles - Abbey Road (1969) [2019 Remaster] [FLAC 24/96]",
        dict(
            artist="The Beatles",
            album="Abbey Road",
            year=1969,
            editions=("Remastered",),
            quality=Quality.HIRES_96,
        ),
    ),
    (
        "Adele - 25 - Deluxe Edition [FLAC 16/44.1]",
        dict(artist="Adele", album="25", editions=("Deluxe",)),
    ),
    # A live album keeps "Live at Wembley" as its title while tagging Live.
    (
        "Adele - Live at Wembley (2015) [FLAC 16/44.1]",
        dict(album="Live at Wembley", editions=("Live",)),
    ),
    # -- various artists --------------------------------------------------
    (
        "VA - Compilation (2005) [MP3 320]",
        dict(
            artist="VA",
            album="Compilation",
            year=2005,
            various_artists=True,
            quality=Quality.LOSSY,
        ),
    ),
    (
        "Various Artists - Jazz Classics (2005) [FLAC 16/44.1]",
        dict(
            artist="Various Artists",
            album="Jazz Classics",
            various_artists=True,
            quality=Quality.CD,
        ),
    ),
    # -- multi-disc markers; CD1 must not be mistaken for CD media --------
    (
        "The Beatles - The White Album (1968) [FLAC] CD1",
        dict(
            artist="The Beatles",
            album="The White Album",
            media=None,
            disc_number=1,
            quality=None,
        ),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] CD2",
        dict(album="The White Album", media=None, disc_number=2),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] Disc 2",
        dict(album="The White Album", media=None, disc_number=2),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 2CD",
        dict(album="The White Album", media=None, disc_count=2),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 2xCD",
        dict(album="The White Album", disc_count=2),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 2-CD",
        dict(album="The White Album", media=None, disc_count=2),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 3-Disc",
        dict(album="The White Album", disc_count=3),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] CD 1 of 2",
        dict(
            album="The White Album",
            media=None,
            disc_number=1,
            disc_count=2,
        ),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 1-01",
        dict(album="The White Album", disc_number=1, track_number=1),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 12 tracks",
        dict(album="The White Album", track_count=12),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC] 12-tracks",
        dict(album="The White Album", track_count=12),
    ),
    # -- scene names ------------------------------------------------------
    (
        "DaftPunk-Discovery-2001-WEB-FLAC-GROUP",
        dict(
            artist="DaftPunk",
            album="Discovery",
            year=2001,
            media="WEB",
            format="FLAC",
            group="GROUP",
            quality=None,
        ),
    ),
    (
        "DaftPunk-Discovery-2001-MP3-320-GROUP",
        dict(
            artist="DaftPunk",
            album="Discovery",
            year=2001,
            format="MP3",
            bitrate=320,
            group="GROUP",
            quality=Quality.LOSSY,
        ),
    ),
    (
        "Artist.Album.2019.FLAC",
        dict(artist="Artist", album="Album", year=2019, format="FLAC"),
    ),
    (
        "Artist_Album_2019_FLAC",
        dict(artist="Artist", album="Album", year=2019, format="FLAC"),
    ),
    (
        "Artist-Album-2019",
        dict(artist="Artist", album="Album", year=2019, format=None),
    ),
    (
        "Artist-Album-2019-GROUP",
        dict(artist="Artist", album="Album", year=2019, group="GROUP"),
    ),
    (
        "Daft_Punk-Discovery-2001-WEB-FLAC-GROUP",
        dict(
            artist="Daft Punk",
            album="Discovery",
            year=2001,
            media="WEB",
            format="FLAC",
            group="GROUP",
        ),
    ),
    (
        "Daft.Punk-Discovery-2001-WEB-FLAC-GROUP",
        dict(
            artist="Daft Punk",
            album="Discovery",
            year=2001,
            media="WEB",
            format="FLAC",
            group="GROUP",
        ),
    ),
    (
        "Artist - Album - 2019 - GROUP",
        dict(artist="Artist", album="Album", year=2019, group="GROUP"),
    ),
    # -- site/group decoration --------------------------------------------
    (
        "Artist - Album (2019) [FLAC] [GROUP]",
        dict(
            artist="Artist",
            album="Album",
            year=2019,
            format="FLAC",
            group="GROUP",
        ),
    ),
    (
        "Linkin Park - Papercuts (2024) [24Bit-96kHz] FLAC [PMEDIA] \u2b50\ufe0f",
        dict(
            artist="Linkin Park",
            album="Papercuts",
            year=2024,
            format="FLAC",
            bit_depth=24,
            sample_rate=96.0,
            group="PMEDIA",
            quality=Quality.HIRES_96,
        ),
    ),
    (
        "Artist - Album (2019) [FLAC] vtwin88cube",
        dict(artist="Artist", album="Album", year=2019, format="FLAC", group="vtwin88cube"),
    ),
    (
        "Artist - Album (2000) [2012 REMASTERED 24-48] FLAC 88",
        dict(
            artist="Artist",
            album="Album",
            year=2000,
            format="FLAC",
            bit_depth=24,
            sample_rate=48.0,
            group="88",
            editions=("Remastered",),
            quality=Quality.HIRES_96,
        ),
    ),
    (
        "Miley Cyrus - Plastic Hearts (2020) FLAC Album [PMEDIA] \u2b50\ufe0f",
        dict(
            artist="Miley Cyrus",
            album="Plastic Hearts",
            year=2020,
            format="FLAC",
            group="PMEDIA",
        ),
    ),
    (
        "The Beatles - The White Album (1968) [FLAC]",
        dict(artist="The Beatles", album="The White Album", year=1968, format="FLAC"),
    ),
    (
        "Kanye West - 808s &amp; Heartbreak (2008) Mp3 320kbps [PMEDIA]",
        dict(
            artist="Kanye West",
            album="808s & Heartbreak",
            year=2008,
            format="MP3",
            bitrate=320,
            group="PMEDIA",
            quality=Quality.LOSSY,
        ),
    ),
    (
        "1989 (Taylor's Version) [FLAC]",
        dict(artist=None, album="1989 (Taylor's Version)", group=None),
    ),
    (
        "Artist-Album-16-44-FLAC-2019",
        dict(
            artist="Artist",
            album="Album",
            year=2019,
            format="FLAC",
            bit_depth=16,
            sample_rate=44.0,
            quality=Quality.CD,
        ),
    ),
    (
        "Artist-Album-24-96-FLAC-2019",
        dict(
            artist="Artist",
            album="Album",
            year=2019,
            format="FLAC",
            bit_depth=24,
            sample_rate=96.0,
            quality=Quality.HIRES_96,
        ),
    ),
    # -- non-Latin text is preserved, not transliterated or dropped -------
    (
        "حسن شماعی‌زاده - گلایه (2019) [FLAC 16-44]",
        dict(
            artist="حسن شماعی‌زاده",
            album="گلایه",
            year=2019,
            quality=Quality.CD,
        ),
    ),
    (
        "محسن-یگانه-2019-FLAC",
        dict(
            artist="محسن",
            album="یگانه",
            year=2019,
            format="FLAC",
            quality=None,
        ),
    ),
    (
        "Ария - Кровь за кровь (1987) [MP3 320]",
        dict(
            artist="Ария",
            album="Кровь за кровь",
            year=1987,
            quality=Quality.LOSSY,
        ),
    ),
    (
        "宇多田ヒカル - First Love (1999) [FLAC 16/44.1]",
        dict(
            artist="宇多田ヒカル",
            album="First Love",
            year=1999,
            quality=Quality.CD,
        ),
    ),
    (
        "فيروز - آهواك (1975) [FLAC 24/96]",
        dict(
            artist="فيروز",
            album="آهواك",
            year=1975,
            quality=Quality.HIRES_96,
        ),
    ),
    # -- non-audio titles -------------------------------------------------
    (
        "Movie.Name.2019.1080p.BluRay.x264-GROUP",
        dict(not_music=True, quality=None, warnings=("not_music",)),
    ),
    (
        "Concert.Film.2020.2160p.UHD.BluRay.HEVC-GROUP",
        dict(not_music=True, quality=None),
    ),
    (
        "Movie.Name.2019.BluRay-GROUP",
        dict(not_music=True, quality=None),
    ),
    (
        "Some.Show.S02E05.1080p.WEB-DL.AAC2.0.H.264-GROUP",
        dict(not_music=True, quality=None),
    ),
    (
        "Game.Name-SKIDROW",
        dict(not_music=True, quality=None),
    ),
    (
        "Some.Game.v1.2.3-CODEX",
        dict(not_music=True, quality=None),
    ),
    (
        "Adobe.Photoshop.2024.v25.0.1.x64",
        dict(not_music=True, quality=None),
    ),
    (
        "Microsoft.Office.2021.Pro.Plus.x86",
        dict(not_music=True, quality=None),
    ),
    # -- ambiguous and arbitrary text ------------------------------------
    (
        "Artist - Album (2019) [24bit] [FLAC]",
        dict(
            format="FLAC",
            bit_depth=24,
            sample_rate=None,
            quality=Quality.HIRES_96,
            warnings=("unknown_flac_spec",),
        ),
    ),
    (
        "Artist - Album (2019) [16/44.1]",
        dict(
            format=None,
            bit_depth=16,
            sample_rate=44.1,
            quality=None,
            warnings=("unknown_format",),
        ),
    ),
    (
        "Artist - Album (2019) [96kHz]",
        dict(format=None, sample_rate=96.0, quality=None),
    ),
    (
        "Artist - Album (2019) [192]",
        dict(
            format=None,
            bitrate=None,
            sample_rate=None,
            quality=None,
            warnings=("ambiguous_bitrate_or_sample_rate",),
        ),
    ),
    (
        "Artist - Album (2019) [V2]",
        dict(format=None, bitrate_mode="V2", quality=None),
    ),
    (
        "Artist - Album (2019) [MP3]",
        dict(format="MP3", bitrate=None, quality=Quality.LOSSY),
    ),
    (
        "Unknown Release",
        dict(
            artist=None,
            album="Unknown Release",
            year=None,
            format=None,
            quality=None,
            warnings=("unknown_format",),
        ),
    ),
]


@pytest.mark.parametrize("title, expected", CASES)
def test_release_table(title, expected):
    check(parse(title), expected)


def test_table_is_large_enough_to_cover_the_ticket():
    # The ticket asks for at least 60 real-world-style names; keep the guard
    # so a future edit cannot quietly shrink the coverage.
    assert len(CASES) >= 60


# ---------------------------------------------------------------------------
# Focused acceptance tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title, quality",
    [
        ("Artist - Album (2019) [FLAC 16/44.1]", Quality.CD),
        ("Artist - Album (2019) [FLAC 16/48]", Quality.CD),
        ("Artist - Album (2019) [FLAC 24/44.1]", Quality.HIRES_96),
        ("Artist - Album (2019) [FLAC 24/96]", Quality.HIRES_96),
        ("Artist - Album (2019) [FLAC 24/192]", Quality.HIRES_192),
        ("Artist - Album (2019) [FLAC 32/192]", Quality.HIRES_192),
        ("Artist - Album (2019) [MP3 320]", Quality.LOSSY),
        ("Artist - Album (2019) [MP3 128]", Quality.LOSSY),
        ("Artist - Album (2019) [FLAC]", None),
        ("Artist - Album (2019) [FLAC 24bit]", Quality.HIRES_96),
        ("Artist - Album (2019) [ALAC 16/44.1]", None),
        ("Artist - Album (2019) [WAV 24/96]", None),
    ],
)
def test_quality_mapping(title, quality):
    assert parse(title).quality is quality


def test_classify_quality_is_pure_over_the_value_object():
    assert (
        classify_quality(ParsedRelease(format="FLAC", bit_depth=16, sample_rate=44.1))
        is Quality.CD
    )
    assert (
        classify_quality(ParsedRelease(format="FLAC", bit_depth=24, sample_rate=44.1))
        is Quality.HIRES_96
    )
    assert (
        classify_quality(ParsedRelease(format="FLAC", bit_depth=24, sample_rate=192.0))
        is Quality.HIRES_192
    )
    assert (
        classify_quality(ParsedRelease(format="FLAC", bit_depth=16, sample_rate=96.0))
        is None
    )
    assert (
        classify_quality(ParsedRelease(format="FLAC", bit_depth=24, sample_rate=None))
        is Quality.HIRES_96
    )
    assert classify_quality(ParsedRelease(format="MP3", bitrate=128)) is Quality.LOSSY
    assert classify_quality(ParsedRelease(format="ALAC", bit_depth=24)) is None
    assert (
        classify_quality(
            ParsedRelease(format="FLAC", bit_depth=24, sample_rate=96, not_music=True)
        )
        is None
    )


def test_mp3_128_is_lossy_but_marked_lower_than_320():
    low = parse("Daft Punk - Discovery (2001) [MP3 128]")
    high = parse("Daft Punk - Discovery (2001) [MP3 320]")

    assert low.quality is Quality.LOSSY
    assert high.quality is Quality.LOSSY
    assert low.bitrate == 128
    assert high.bitrate == 320
    assert low.bitrate < high.bitrate
    assert "low_bitrate" in low.warnings
    assert "low_bitrate" not in high.warnings


def test_unknown_flac_specs_never_get_a_tier():
    for title in (
        "Artist - Album [FLAC]",
        "Artist - Album [FLAC 96kHz]",
        "Artist - Album [FLAC 192]",
        "Artist - Album [FLAC 16bit]",
    ):
        parsed = parse(title)
        assert parsed.format == "FLAC"
        assert parsed.quality is None, title


def test_24bit_flac_without_a_rate_is_at_least_hires():
    # Bit depth above 16 can never be CD.  The exact rate is probed after
    # download, but selection must not rank it below a known CD release.
    parsed = parse("Artist - Album [FLAC 24bit]")

    assert parsed.format == "FLAC"
    assert parsed.quality is Quality.HIRES_96


def test_every_non_flac_or_mp3_release_is_flagged_unsupported():
    for title in (
        "Artist - Album (2019) [ALAC 16/44.1]",
        "Artist - Album (2019) [WAV 24/96]",
        "Artist - Album (2019) [OGG 320kbps]",
        "Artist - Album (2019) [16/44.1]",
        "Unknown Release",
    ):
        parsed = parse(title)
        assert parsed.quality is None, title
        assert "unsupported_format" in parsed.warnings, title


def test_cd1_is_a_disc_marker_not_cd_media():
    parsed = parse("The Beatles - The White Album (1968) [FLAC] CD1")
    assert parsed.media is None
    assert parsed.disc_number == 1

    explicit = parse("The Beatles - The White Album (1968) [CD] [FLAC] CD1")
    assert explicit.media == "CD"
    assert explicit.disc_number == 1


def test_various_artists_and_multi_disc():
    va = parse("VA - Now That's What I Call Music! 100 (2019) [MP3 320]")
    assert va.various_artists is True
    assert va.artist == "VA"

    multi = parse("The Beatles - The White Album (1968) [FLAC 24/96] CD 1 of 2")
    assert multi.disc_number == 1
    assert multi.disc_count == 2
    assert multi.media is None
    assert multi.album == "The White Album"


def test_non_audio_titles_are_flagged_not_music():
    for title in (
        "Movie.Name.2019.1080p.BluRay.x264-GROUP",
        "Some.Show.S02E05.1080p.WEB-DL.AAC2.0.H.264-GROUP",
        "Game.Name-SKIDROW",
        "Adobe.Photoshop.2024.v25.0.1.x64",
    ):
        parsed = parse(title)
        assert parsed.not_music is True, title
        assert parsed.quality is None
        assert "not_music" in parsed.warnings


def test_category_is_a_hint_not_truth():
    # A FLAC title wins over a non-audio category.
    parsed = parse(
        "Artist - Album (2019) [FLAC 24/96]",
        categories=("Movies",),
    )
    assert parsed.not_music is False
    assert parsed.quality is Quality.HIRES_96

    # With no audio signal of its own, a non-audio category is useful.
    unsure = parse("Some.Name.2019", categories=("Movies",))
    assert unsure.not_music is True

    audio = parse("Some.Name.2019", categories=("Audio",))
    assert audio.not_music is False


def test_year_edition_media_artist_album_have_confidence_and_warnings():
    parsed = parse(
        "The Beatles - Abbey Road (1969) [Deluxe Edition] [WEB] [FLAC 24/96]"
    )
    assert parsed.artist == "The Beatles"
    assert parsed.album == "Abbey Road"
    assert parsed.year == 1969
    assert parsed.editions == ("Deluxe",)
    assert parsed.media == "WEB"
    assert parsed.format == "FLAC"
    assert parsed.bit_depth == 24
    assert parsed.sample_rate == 96.0
    assert parsed.quality is Quality.HIRES_96
    assert 0.0 <= parsed.confidence <= 1.0
    assert parsed.confidence >= 0.8
    assert parsed.warnings == ()


def test_unknown_fields_stay_none_instead_of_being_invented():
    parsed = parse("Some Untitled Release")
    assert parsed.artist is None
    assert parsed.year is None
    assert parsed.editions == ()
    assert parsed.media is None
    assert parsed.format is None
    assert parsed.bitrate is None
    assert parsed.bit_depth is None
    assert parsed.sample_rate is None
    assert parsed.disc_count is None
    assert parsed.track_count is None
    assert parsed.quality is None
    assert parsed.confidence < 0.5


def test_as_dict_is_json_safe_and_carries_the_quality():
    import json

    parsed = parse("Artist - Album (2019) [FLAC 24/192]")
    payload = parsed.as_dict()
    assert payload["quality"] == int(Quality.HIRES_192)
    assert payload["bit_depth"] == 24
    assert payload["sample_rate"] == 192.0
    assert json.loads(json.dumps(payload))["album"] == "Album"


@pytest.mark.parametrize(
    "title",
    [
        "",
        " ",
        "\n\t ",
        "!!!",
        "???",
        "🎵🎵🎵",
        "a" * 5000,
        "Artist - Album (2019) [FLAC 24/96] " + "🎵 " * 50,
        "Artist\x00Album\x00[FLAC 24/96]",
        "(((([[[[{{{{",
        "Artist - Album [FLAC 24/96",
        "😀 - 🎉 (2019) [MP3 320]",
        "Artist - Album (2019) [FLAC 24/96] " * 20,
    ],
)
def test_parser_never_raises_on_arbitrary_text(title):
    parsed = parse_release(title)
    assert isinstance(parsed, ParsedRelease)
    assert 0.0 <= parsed.confidence <= 1.0


def test_empty_title_returns_a_low_confidence_result():
    parsed = parse_release("")
    assert parsed.album is None
    assert parsed.quality is None
    assert parsed.confidence == 0.0
    assert "empty_title" in parsed.warnings


def test_release_argument_is_accepted_and_used_when_title_is_empty():
    release = Release(title="Artist - Album (2019) [MP3 320]")
    parsed = parse_release("", release)
    assert parsed.album == "Album"
    assert parsed.quality is Quality.LOSSY


def test_parser_is_deterministic():
    title = "Artist - Album (2019) [FLAC 24/96] [Deluxe Edition]"
    assert parse(title) == parse(title)


# ---------------------------------------------------------------------------
# Issue #20: common title words are not non-music signals on their own
# ---------------------------------------------------------------------------

_AMBIGUOUS_TITLE_MUSIC = [
    "Mastodon - Crack the Skye (2009) [FLAC 16-44]",
    "INXS - Switch (2005) [FLAC 16-44]",
    "Regina Spektor - Windows (2006) [FLAC 16-44]",
    "Artist - Office (2020) [FLAC 24-96]",
    "Artist - Serial (2019) [FLAC 16-44]",
    "Artist - Empress (2018) [FLAC 16-44]",
    "Artist - Avi (2015) [FLAC 16-44]",
]


@pytest.mark.parametrize("title", _AMBIGUOUS_TITLE_MUSIC)
def test_ambiguous_title_words_do_not_mark_audio_release_as_not_music(title):
    parsed = parse(title)
    assert parsed.not_music is False, title
    assert "not_music" not in parsed.warnings, title
    assert parsed.quality is not None, title


def test_ambiguous_title_word_does_not_block_selection():
    title = "Mastodon - Crack the Skye (2009) [FLAC 16-44]"
    parsed = parse_release(title)
    release = Release(
        title=title,
        parsed=parsed.as_dict(),
        quality=parsed.quality,
        seeders=10,
    )
    acquisition = Album(
        id="a",
        title="Crack the Skye",
        artist="Mastodon",
        year=2009,
        tracks_count=7,
    )
    selection = choose([release], acquisition, Quality.HIRES_192)
    assert selection.selected
    assert selection.reason is None


def test_ambiguous_keyword_without_a_music_shape_is_still_not_music():
    # The guard must not turn genuine episode/game scene names into music:
    # these have no spaced separator and no audio signal.
    for title in (
        "Some.Game.v1.2.3-CODEX",
        "Game.Name-EMPRESS",
        "Movie.Name.2019.4K.AVI",
    ):
        assert parse(title).not_music is True, title


# ---------------------------------------------------------------------------
# Issue #21: a year inside an artist or album title is not release metadata
# ---------------------------------------------------------------------------

_YEAR_LIKE_TITLES = [
    ("Taylor Swift - 1989 [FLAC 24-96]", "Taylor Swift", "1989", None),
    ("Prince - 1999 [FLAC 16-44]", "Prince", "1999", None),
    ("Artist - 1985 [FLAC 16-44]", "Artist", "1985", None),
    ("The 1975 - Somebody Else [FLAC 16-44]", "The 1975", "Somebody Else", None),
    (
        "Taylor Swift - 1989 (Taylor's Version) [FLAC 24-96]",
        "Taylor Swift",
        "1989 (Taylor's Version)",
        None,
    ),
]


@pytest.mark.parametrize("title, artist, album, year", _YEAR_LIKE_TITLES)
def test_year_like_artist_and_album_titles_survive_parsing(title, artist, album, year):
    parsed = parse(title)
    assert parsed.artist == artist, title
    assert parsed.album == album, title
    assert parsed.year == year, title


def test_year_metadata_is_still_extracted_next_to_a_year_like_album():
    parsed = parse("Artist - 1989 (1989) [FLAC 24/96]")
    assert parsed.artist == "Artist"
    assert parsed.album == "1989"
    assert parsed.year == 1989


# ---------------------------------------------------------------------------
# Issue #25: a bare kHz must not survive an unbracketed depth/rate spec
# ---------------------------------------------------------------------------

_UNBRACKETED_SPEC_TITLES = [
    ("Artist - Album (2020) FLAC 24bit-192kHz (WEB)", 24, 192.0),
    ("Artist - Album (2020) FLAC 24bit/192kHz", 24, 192.0),
    ("Artist - Album (2020) FLAC 24bit-192 kHz", 24, 192.0),
    ("Artist - Album (2020) FLAC 16bit-44.1kHz", 16, 44.1),
]


@pytest.mark.parametrize("title, depth, rate", _UNBRACKETED_SPEC_TITLES)
def test_unbracketed_depth_rate_does_not_leave_khz_in_album(title, depth, rate):
    parsed = parse(title)
    assert parsed.album == "Album", title
    assert parsed.bit_depth == depth, title
    assert parsed.sample_rate == rate, title





# ---------------------------------------------------------------------------
# Lossless releases whose name omits the codec token, and scene years
# ---------------------------------------------------------------------------

def test_lossless_category_rescues_a_title_without_a_codec_token():
    # The Pirate Bay's 808s & Heartbreak FLAC rip is titled
    # "Artist - Year - Album-GROUP"; the codec is only in the Torznab
    # category (3040 = Audio/Lossless).
    release = Release(
        title="Kanye West - 2008 - 808s & Heartbreak-PatruDoi",
        categories=("3040",),
    )
    parsed = parse_release(release.title, release)

    assert parsed.artist == "Kanye West"
    assert parsed.album == "808s & Heartbreak"
    assert parsed.year == 2008
    assert parsed.format == "FLAC"
    assert parsed.quality is None  # no bit depth/rate in the name
    assert "format_from_category" in parsed.warnings
    assert "unknown_flac_spec" in parsed.warnings


def test_lossless_category_is_not_used_when_the_title_names_mp3():
    release = Release(
        title="Kanye West - 808s & Heartbreak (2008) Mp3 320kbps [PMEDIA]",
        categories=("3040",),
    )
    parsed = parse_release(release.title, release)

    assert parsed.format == "MP3"
    assert parsed.quality is Quality.LOSSY
    assert "format_from_category" not in parsed.warnings


def test_lossless_category_is_not_used_when_mp3_category_also_present():
    release = Release(
        title="Kanye West - 2008 - 808s & Heartbreak-PatruDoi",
        categories=("3010", "3040"),
    )
    parsed = parse_release(release.title, release)

    assert parsed.format is None
    assert "unsupported_format" in parsed.warnings


def test_year_between_hyphens_is_release_metadata_without_a_codec_token():
    parsed = parse("Kanye West - 2008 - 808s & Heartbreak-PatruDoi")
    assert parsed.year == 2008
    assert parsed.artist == "Kanye West"
    assert parsed.album == "808s & Heartbreak"


def test_year_prefixed_vinyl_name_strips_info_and_uploader_brackets():
    parsed = parse(
        "2003 Linkin Park Meteora [German Vinyl 24 192 FLAC][marmalin]"
    )
    assert parsed.artist is None
    assert parsed.album == "Linkin Park Meteora"
    assert parsed.year == 2003
    assert parsed.format == "FLAC"
    assert parsed.bit_depth == 24
    assert parsed.sample_rate == 192.0
    assert parsed.quality == Quality.HIRES_192


def test_space_separated_depth_rate_pair_is_a_hires_spec():
    parsed = parse("Linkin Park - Meteora (2003) FLAC 24 192")
    assert parsed.bit_depth == 24
    assert parsed.sample_rate == 192.0
    assert parsed.quality == Quality.HIRES_192


def test_hyphenated_bit_depth_before_the_rate_is_parsed():
    # "24-bit/96 kHz" is as common as "24bit/96"; the hyphen used to hide the
    # depth and leave the release ranked as an unknown FLAC spec.
    for title, depth, rate, quality in (
        (
            "Pink Floyd - The Wall (1979) [FLAC 24-bit/96 kHz]",
            24,
            96.0,
            Quality.HIRES_96,
        ),
        (
            "Pink Floyd - The Wall (1979) [FLAC 16-bit/44.1 kHz]",
            16,
            44.1,
            Quality.CD,
        ),
        (
            "Pink Floyd - The Wall (1979) [FLAC 24-bit/192 kHz]",
            24,
            192.0,
            Quality.HIRES_192,
        ),
        (
            "Pink Floyd - The Wall (1979) [FLAC 24 bit / 48 kHz]",
            24,
            48.0,
            Quality.HIRES_96,
        ),
    ):
        parsed = parse(title)
        assert parsed.bit_depth == depth, title
        assert parsed.sample_rate == rate, title
        assert parsed.quality == quality, title


def test_bare_44_shorthand_normalises_to_44_1():
    # LimeTorrents writes "[Flac 24 44]"; 44 is not a real rate but it is the
    # site's shorthand for 44.1 kHz.
    parsed = parse("Falling In Reverse  Popular Monster (2024 Rock) [Flac 24 44]")
    assert parsed.format == "FLAC"
    assert parsed.bit_depth == 24
    assert parsed.sample_rate == 44.1
    assert parsed.quality == Quality.HIRES_96


def test_dot_separated_depth_rate_pair_is_parsed_for_flac():
    # Vinyl rips write "24.192" for 24-bit/192 kHz.  Without the dot the
    # depth vanished and the release ranked as an unknown FLAC spec.
    parsed = parse("Halestorm - The Strange Case Of... [FLAC 24.192] {VINYL}")
    assert parsed.format == "FLAC"
    assert parsed.bit_depth == 24
    assert parsed.sample_rate == 192.0
    assert parsed.quality == Quality.HIRES_192


def test_hires_tag_without_a_rate_is_ranked_as_96k():
    parsed = parse(
        "Linkin Park - Meteora [Deluxe Version] [2003] [2016] "
        "[Hi-Res] [FLAC-24Bit]-Sc4r3cr0w"
    )
    assert parsed.format == "FLAC"
    assert parsed.bit_depth == 24
    assert parsed.sample_rate == 96.0
    assert parsed.quality == Quality.HIRES_96
    assert "hires_rate_assumed_96k" in parsed.warnings


def test_hires_tag_with_an_explicit_rate_keeps_that_rate():
    parsed = parse("Artist - Album [Hi-Res FLAC 24-192]")
    assert parsed.sample_rate == 192.0
    assert parsed.quality == Quality.HIRES_192
    assert "hires_rate_assumed_96k" not in parsed.warnings


def test_truncated_metadata_bracket_does_not_leak_into_the_album():
    # The indexer truncates this name before the closing parenthesis.  The
    # leftover "tracks+cue" words used to become part of the album title, so
    # an exact FLAC pack failed the album gate.
    parsed = parse(
        "We Are The Fallen - Tear The World Down - 2010, FLAC (tracks+cue ..."
    )

    assert parsed.artist == "We Are The Fallen"
    assert parsed.album == "Tear The World Down"
    assert parsed.format == "FLAC"


def test_truncated_bracket_with_a_title_word_keeps_the_word():
    parsed = parse("Artist - Album (Unplugged")

    assert parsed.album == "Album Unplugged"


def test_genre_tail_after_the_format_bracket_is_not_part_of_the_album():
    # TPB/Knaben often append the genre after the "(year FORMAT)" block.
    # "Black Anima (2019 FLAC) Gothic Metal" is the Black Anima album.
    parsed = parse("Lacuna Coil - Black Anima (2019 FLAC) Gothic Metal")

    assert parsed.artist == "Lacuna Coil"
    assert parsed.album == "Black Anima"
    assert parsed.format == "FLAC"


def test_catalogue_bracket_before_the_year_is_not_part_of_the_album():
    # "Delain  Apocalypse   Chill [Napalm  NPR 911 DP  Replica] (2020)"
    parsed = parse("Delain  Apocalypse   Chill [Napalm  NPR 911 DP  Replica] (2020)")

    assert parsed.album == "Delain Apocalypse Chill"
    assert parsed.year == 2020


# ---------------------------------------------------------------------------
# Issue #83: technical/edition words in artist or album names survive
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title, artist, album",
    [
        (
            "Neil Diamond - 12 Songs (2005) [FLAC 16/44.1]",
            "Neil Diamond",
            "12 Songs",
        ),
        (
            "Artist - Web of Lies (2019) [FLAC 16/44.1] 10 tracks",
            "Artist",
            "Web of Lies",
        ),
        (
            "Digital Underground - Sex Packets (1990) [FLAC 16/44.1]",
            "Digital Underground",
            "Sex Packets",
        ),
        (
            "Artist - Live (2019) [FLAC 16/44.1]",
            "Artist",
            "Live",
        ),
        (
            "Artist - Vinyl (2019) [FLAC 16/44.1]",
            "Artist",
            "Vinyl",
        ),
    ],
)
def test_media_track_count_and_edition_words_in_names_survive_parsing(
    title, artist, album
):
    parsed = parse(title)

    assert parsed.artist == artist, title
    assert parsed.album == album, title


# ---------------------------------------------------------------------------
# Issue #84: bare numbers outside technical metadata are not sample rates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Artist - Complete Works (2020) [FLAC 24bit] 192 tracks",
        "Artist - Album (2020) FLAC 24bit 48 tracks",
        "48 tracks FLAC 24bit",
        "Artist - 192 (2020) [FLAC 24bit]",
        "Artist - Album (2020) [FLAC 24bit] 192",
        "Artist - Album (2020) [FLAC 24bit] 96",
    ],
)
def test_bare_numbers_outside_bracketed_specs_are_not_sample_rates(title):
    parsed = parse(title)

    assert parsed.bit_depth == 24, title
    assert parsed.sample_rate is None, title
    assert parsed.quality is Quality.HIRES_96, title


def test_bracketed_bare_rate_still_works():
    parsed = parse("Adele - 25 (2015) [FLAC 192]")

    assert parsed.sample_rate == 192.0
