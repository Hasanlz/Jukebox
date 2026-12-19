"""Pure-function tests for the torrent release matcher and selection policy.

Every case builds synthetic :class:`Release` objects through the real ticket-08
parser, then exercises scoring and :func:`choose` without any network, clock or
filesystem access.  The table covers each acceptance criterion in ticket 09
plus the tie-break order, VA compilations, multi-disc counts, non-Latin names,
unknown seeders and the "no candidate disappears" partition guarantee.
"""

import hashlib
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jukebox.domain import Album, Quality, Release, Track
from jukebox.queue._model import Acquisition
from jukebox.torrent import (
    MATCH_THRESHOLD,
    CandidateCache,
    choose,
    score_album,
    score_track,
    search_queries,
)
from jukebox.torrent._match import REASONS
from jukebox.torrent._release import parse_release

# The rejection taxonomy is part of the user-facing contract, so the tests
# spell it out rather than trusting the module's own constants.
LOSSY = "only lossy (needs --allow-lossy)"
CEILING = "only above quality ceiling (needs --allow-better)"
THRESHOLD = "below match threshold"
SEEDERS = "no seeders"
UNSUPPORTED = "unsupported format"
NOT_MUSIC = "not music"

ALBUM = "The Dark Side of the Moon"
ARTIST = "Pink Floyd"
YEAR = 1973


def make_release(
    title: str,
    *,
    seeders: int | None = 10,
    size: int | None = 1000,
    info_hash: str | None = None,
    duration: int | None = None,
    **kwargs,
) -> Release:
    """Parse ``title`` exactly as the indexer path would, then wrap it."""

    categories = tuple(kwargs.get("categories") or ())
    parsed = parse_release(
        title, Release(title=title, categories=categories)
    ).as_dict()
    if duration is not None:
        parsed["duration_seconds"] = duration
    quality = parsed.get("quality")
    return Release(
        title=title,
        seeders=seeders,
        size=size,
        info_hash=info_hash or hashlib.sha1(title.encode()).hexdigest()[:40],
        parsed=parsed,
        quality=None if quality is None else Quality(quality),
        **kwargs,
    )


def album(
    *,
    title: str = ALBUM,
    artist: str = ARTIST,
    year: int | None = YEAR,
    tracks_count: int | None = None,
) -> Album:
    return Album(
        id="album-1",
        title=title,
        artist=artist,
        year=year,
        tracks_count=tracks_count,
    )


def track(
    *,
    title: str = "Money",
    artist: str = ARTIST,
    album_name: str | None = ALBUM,
    year: int | None = YEAR,
    duration: int | None = 383,
    track_total: int | None = None,
) -> Track:
    return Track(
        id="track-1",
        title=title,
        artist=artist,
        album=album_name,
        year=year,
        duration_seconds=duration,
        track_total=track_total,
    )


def studio(**kwargs) -> Release:
    return make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 10 tracks", **kwargs
    )


# ---------------------------------------------------------------------------
# score_album
# ---------------------------------------------------------------------------


def test_wrong_album_by_same_artist_does_not_pass_threshold():
    acquisition = album(tracks_count=10)
    wrong = make_release(
        "Pink Floyd - Wish You Were Here (1975) [FLAC 16/44.1]"
    )

    assert score_album(wrong, acquisition) < MATCH_THRESHOLD
    selection = choose([wrong], acquisition, Quality.CD)
    assert not selection
    assert selection.reason == THRESHOLD
    assert selection.rejected[0].reason == THRESHOLD


@pytest.mark.parametrize(
    "wrong_album",
    ["Album 2", "The Album", "Another Album", "Album Live"],
)
def test_near_duplicate_album_names_stay_below_threshold(wrong_album):
    acquisition = album(tracks_count=10)
    # Perfect artist, year and track count: the other components must not be
    # able to carry a different album over the line on their own.
    wrong = make_release(
        f"{ARTIST} - {wrong_album} ({YEAR}) [FLAC 16/44.1] 10 tracks"
    )

    assert score_album(wrong, acquisition) < MATCH_THRESHOLD
    selection = choose([wrong], acquisition, Quality.CD)
    assert not selection
    assert selection.reason == THRESHOLD
    assert selection.rejected[0].reason == THRESHOLD


def test_an_extra_word_does_not_slip_through_a_long_title():
    acquisition = album(title="The Dark Side of the Moon", tracks_count=10)
    # Character similarity is 0.96 here; only a word-aware title gate rejects
    # the sequel.
    sequel = make_release(
        "Pink Floyd - The Dark Side of the Moon 2 (1973) [FLAC 16/44.1] "
        "10 tracks"
    )

    assert score_album(sequel, acquisition) < MATCH_THRESHOLD


@pytest.mark.parametrize(
    "release_title",
    [
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 10 tracks",
        f"{ARTIST} - the dark side of the moon ({YEAR}) [FLAC 16/44.1] "
        "10 tracks",
        f"{ARTIST} - {ALBUM}! ({YEAR}) [FLAC 16/44.1] 10 tracks",
        f"{ARTIST} - {ALBUM} (Remastered) ({YEAR}) [FLAC 16/44.1] 10 tracks",
        f"{ARTIST} - {ALBUM} (Deluxe Edition) ({YEAR}) [FLAC 16/44.1] "
        "10 tracks",
    ],
)
def test_title_floor_keeps_exact_punctuation_case_and_edition_variants(
    release_title,
):
    acquisition = album(tracks_count=10)
    release = make_release(release_title)

    assert score_album(release, acquisition) >= MATCH_THRESHOLD
    assert choose([release], acquisition, Quality.CD).best is release


def test_release_that_drops_a_leading_article_still_matches():
    acquisition = album(tracks_count=10)
    dropped = make_release(
        "Pink Floyd - Dark Side of the Moon (1973) [FLAC 16/44.1] 10 tracks"
    )

    assert score_album(dropped, acquisition) >= MATCH_THRESHOLD


@pytest.mark.parametrize("tag", ["Live", "Karaoke", "Tribute"])
def test_studio_release_beats_live_karaoke_tribute(tag):
    acquisition = album(tracks_count=10)
    good = studio()
    bad = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [{tag}] [FLAC 16/44.1] 10 tracks"
    )

    assert score_album(good, acquisition) > score_album(bad, acquisition)
    selection = choose([bad, good], acquisition, Quality.CD)
    assert selection.best is good
    assert selection.selected[0].release is good


@pytest.mark.parametrize(
    "tag",
    [
        "Live",
        "Bootleg",
        "Karaoke",
        "Instrumental",
        "Tribute",
        "Cover",
        "Demo",
        "Incomplete",
        "Sample",
        "Interview",
    ],
)
def test_each_penalty_lowers_the_score(tag):
    acquisition = album(tracks_count=10)
    good = studio()
    variant = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [{tag}] [FLAC 16/44.1] 10 tracks"
    )

    assert score_album(variant, acquisition) < score_album(good, acquisition)


def test_penalty_is_not_applied_to_an_acquisition_that_asks_for_it():
    live_album = album(title="Live at Wembley", tracks_count=10)
    plain = make_release(
        "Pink Floyd - Live at Wembley (1974) [FLAC 16/44.1] 10 tracks"
    )
    tagged_live = make_release(
        "Pink Floyd - Live at Wembley (1974) [Live] [FLAC 16/44.1] 10 tracks"
    )
    karaoke = make_release(
        "Pink Floyd - Live at Wembley (1974) [Karaoke] [FLAC 16/44.1] "
        "10 tracks"
    )

    assert score_album(plain, live_album) >= MATCH_THRESHOLD
    # The request itself says "Live", so the same tag on the release is not
    # treated as release noise; a different penalty still applies.
    assert score_album(tagged_live, live_album) == pytest.approx(
        score_album(plain, live_album)
    )
    assert score_album(karaoke, live_album) < score_album(plain, live_album)


def test_album_pack_with_correct_track_count_beats_a_single():
    acquisition = album(tracks_count=10)
    pack = studio()
    single = make_release(f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1]")

    assert score_album(pack, acquisition) > score_album(single, acquisition)
    selection = choose([single, pack], acquisition, Quality.CD)
    assert selection.best is pack
    # Both are acceptable: the loser of the preference is not "rejected".
    assert len(selection.selected) == 2
    assert selection.rejected == ()


def test_year_uses_a_one_year_tolerance():
    acquisition = album(tracks_count=10)
    exact = studio()
    next_year = make_release(
        f"{ARTIST} - {ALBUM} (1974) [FLAC 16/44.1] 10 tracks"
    )
    far = make_release(f"{ARTIST} - {ALBUM} (1976) [FLAC 16/44.1] 10 tracks")

    assert score_album(exact, acquisition) == pytest.approx(
        score_album(next_year, acquisition)
    )
    assert score_album(next_year, acquisition) > score_album(far, acquisition)


def test_edition_and_media_agreement_are_scored_when_known():
    acquisition = SimpleNamespace(
        title=ALBUM,
        artist=ARTIST,
        year=YEAR,
        tracks_count=10,
        edition="Deluxe",
        media="CD",
    )
    deluxe_cd = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [Deluxe Edition] [CD] "
        "[FLAC 16/44.1] 10 tracks"
    )
    plain_cd = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [CD] [FLAC 16/44.1] 10 tracks"
    )
    deluxe_vinyl = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [Deluxe Edition] [Vinyl] "
        "[FLAC 16/44.1] 10 tracks"
    )

    assert score_album(deluxe_cd, acquisition) > score_album(plain_cd, acquisition)
    assert score_album(deluxe_cd, acquisition) > score_album(
        deluxe_vinyl, acquisition
    )


def test_various_artists_compilation_matches_on_album_and_year():
    acquisition = album(
        title="Now That's What I Call Music 50",
        artist="Various Artists",
        year=2000,
        tracks_count=40,
    )
    compilation = make_release(
        "VA - Now That's What I Call Music 50 (2000) "
        "[FLAC 16/44.1] 40 tracks"
    )
    unrelated = make_release(
        "VA - Hits of the 90s (2000) [FLAC 16/44.1] 40 tracks"
    )

    assert score_album(compilation, acquisition) >= MATCH_THRESHOLD
    assert choose([compilation], acquisition, Quality.CD).best is compilation
    assert score_album(unrelated, acquisition) < MATCH_THRESHOLD


def test_multi_disc_track_counts_are_totalled():
    acquisition = album(tracks_count=24)
    two_discs = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 2CD 12 tracks"
    )
    one_disc = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 12 tracks"
    )

    assert score_album(two_discs, acquisition) > score_album(
        one_disc, acquisition
    )
    selection = choose([one_disc, two_discs], acquisition, Quality.CD)
    assert selection.best is two_discs


def test_non_latin_names_are_matched_without_collapsing():
    acquisition = album(
        title="آلبوم",
        artist="محسن ابراهیمزاده",
        year=2020,
        tracks_count=10,
    )
    right = make_release(
        "محسن ابراهیمزاده - آلبوم (2020) [FLAC 16/44.1] 10 tracks"
    )
    wrong = make_release(
        "محسن ابراهیمزاده - آهنگ دیگر (2020) [FLAC 16/44.1] 10 tracks"
    )

    assert score_album(right, acquisition) >= MATCH_THRESHOLD
    assert choose([right], acquisition, Quality.CD).best is right
    assert score_album(wrong, acquisition) < MATCH_THRESHOLD


def test_acquisition_value_object_is_duck_typed():
    acquisition = Acquisition(
        id="acq-1",
        key="pink floyd|the dark side of the moon",
        title=ALBUM,
        artist=ARTIST,
        kind="album",
        album=ALBUM,
        year=YEAR,
    )
    release = studio()

    assert score_album(release, acquisition) >= MATCH_THRESHOLD
    assert choose([release], acquisition, Quality.CD).best is release


# ---------------------------------------------------------------------------
# score_track
# ---------------------------------------------------------------------------


def test_track_uses_duration_to_separate_recordings():
    wanted = track()
    exact = make_release(
        f"{ARTIST} - Money ({YEAR}) [FLAC 16/44.1]", duration=383
    )
    far = make_release(
        f"{ARTIST} - Money ({YEAR}) [FLAC 16/44.1]", duration=460
    )

    assert score_track(exact, wanted) >= MATCH_THRESHOLD
    assert score_track(exact, wanted) > score_track(far, wanted)


def test_track_rejects_a_different_artist_even_with_the_same_title():
    wanted = track()
    cover = make_release(
        f"Some Other Band - Money ({YEAR}) [FLAC 16/44.1]", duration=383
    )

    assert score_track(cover, wanted) == 0.0


def test_track_acquisition_prefers_single_then_falls_back_to_the_pack():
    wanted = track(track_total=10)
    single = make_release(
        f"{ARTIST} - Money ({YEAR}) [FLAC 16/44.1]", duration=383
    )
    pack = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 10 tracks"
    )

    both = choose([pack, single], wanted, Quality.CD)
    assert both.best is single
    assert len(both.selected) == 2

    only_pack = choose([pack], wanted, Quality.CD)
    assert only_pack.best is pack
    assert score_track(single, wanted) >= MATCH_THRESHOLD


# ---------------------------------------------------------------------------
# choose: quality gates
# ---------------------------------------------------------------------------


def test_cd_ceiling_never_selects_hires_without_allow_better():
    acquisition = album(tracks_count=10)
    cd = studio(seeders=1, size=9000, info_hash="cd")
    hires = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 24/96]", seeders=100, size=100
    )

    selection = choose([hires, cd], acquisition, Quality.CD)
    assert selection.best is cd
    assert selection.rejected[0].release is hires
    assert selection.rejected[0].reason == CEILING

    permitted = choose([hires, cd], acquisition, Quality.CD, allow_better=True)
    assert permitted.best is hires


def test_only_above_the_ceiling_reports_the_actionable_reason():
    acquisition = album(tracks_count=10)
    hires = make_release(f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 24/96]")

    selection = choose([hires], acquisition, Quality.CD)
    assert not selection
    assert selection.reason == CEILING
    assert selection.rejected[0].reason == CEILING


def test_lossy_is_rejected_with_the_exact_reason_until_opted_in():
    acquisition = album(tracks_count=10)
    mp3 = make_release(f"{ARTIST} - {ALBUM} ({YEAR}) [MP3 320]")

    blocked = choose([mp3], acquisition, Quality.CD)
    assert not blocked
    assert blocked.reason == LOSSY
    assert blocked.rejected[0].reason == LOSSY

    allowed = choose([mp3], acquisition, Quality.CD, allow_lossy=True)
    assert allowed.best is mp3


def test_mp3_320_outranks_mp3_128_at_equal_match_score():
    acquisition = album(tracks_count=10)
    mp3_320 = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [MP3 320]",
        seeders=1,
        size=900,
        info_hash="a",
    )
    mp3_128 = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [MP3 128]",
        seeders=100,
        size=100,
        info_hash="b",
    )

    assert score_album(mp3_320, acquisition) == pytest.approx(
        score_album(mp3_128, acquisition)
    )
    selection = choose(
        [mp3_128, mp3_320],
        acquisition,
        Quality.CD,
        allow_lossy=True,
    )
    assert selection.best is mp3_320


def test_unsupported_format_and_non_music_get_their_own_reasons():
    acquisition = album(tracks_count=10)
    wav = make_release(f"{ARTIST} - {ALBUM} ({YEAR}) [WAV]")
    video = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 24/96] 1080p x264"
    )

    selection = choose([wav, video], acquisition, Quality.CD)
    reasons = {
        entry.release.info_hash: entry.reason for entry in selection.rejected
    }
    assert reasons[wav.info_hash] == UNSUPPORTED
    assert reasons[video.info_hash] == NOT_MUSIC


# ---------------------------------------------------------------------------
# choose: seeders and partitioning
# ---------------------------------------------------------------------------


def test_unknown_seeders_are_neutral_not_fatal():
    acquisition = album(tracks_count=10)
    unknown = studio(seeders=None)

    selection = choose([unknown], acquisition, Quality.CD, min_seeders=10)
    assert selection.best is unknown


def test_zero_seeders_is_rejected_as_no_seeders():
    acquisition = album(tracks_count=10)
    dead = studio(seeders=0)

    selection = choose([dead], acquisition, Quality.CD, min_seeders=1)
    assert not selection
    assert selection.reason == SEEDERS
    assert selection.rejected[0].reason == SEEDERS


def test_no_candidate_silently_disappears():
    acquisition = album(tracks_count=10)
    candidates = [
        studio(seeders=10, info_hash="good"),
        make_release(
            f"{ARTIST} - {ALBUM} ({YEAR}) [MP3 320]",
            seeders=10,
            info_hash="lossy",
        ),
        make_release(
            f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 24/96]",
            seeders=10,
            info_hash="hires",
        ),
        make_release(
            "Pink Floyd - Wish You Were Here (1975) [FLAC 16/44.1]",
            seeders=10,
            info_hash="wrong",
        ),
        make_release(
            f"{ARTIST} - {ALBUM} ({YEAR}) [WAV]",
            seeders=10,
            info_hash="wav",
        ),
        make_release(
            f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 24/96] 1080p x264",
            seeders=10,
            info_hash="video",
        ),
        studio(seeders=0, info_hash="dead"),
    ]

    selection = choose(candidates, acquisition, Quality.CD)
    partitioned = (*selection.selected, *selection.rejected)
    assert len(partitioned) == len(candidates)
    assert {entry.release.info_hash for entry in partitioned} == {
        candidate.info_hash for candidate in candidates
    }
    assert {entry.release.info_hash for entry in selection.selected} == {"good"}
    assert all(entry.reason in REASONS for entry in selection.rejected)


def test_empty_candidate_list_reports_no_release():
    selection = choose([], album(), Quality.CD)

    assert not selection
    assert selection.selected == ()
    assert selection.rejected == ()
    assert selection.reason == "no release found"


# ---------------------------------------------------------------------------
# choose: deterministic ranking
# ---------------------------------------------------------------------------


def test_tiebreaks_quality_score_seeders_size_then_hash():
    acquisition = album(tracks_count=10)
    # Higher tier wins even with fewer seeders and a worse score.
    hires = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 24/96]",
        seeders=1,
        size=9000,
        info_hash="ffff",
    )
    # Correct track count wins on score despite fewer seeders.
    cd_scored = studio(seeders=2, size=5000, info_hash="eeee")
    # Lower score but more seeders and a smaller payload.
    cd_other = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1]",
        seeders=100,
        size=100,
        info_hash="dddd",
    )

    selection = choose(
        [cd_other, hires, cd_scored], acquisition, Quality.HIRES_96
    )
    assert [entry.release for entry in selection.selected] == [
        hires,
        cd_scored,
        cd_other,
    ]


def test_seeders_then_size_then_hash_break_equal_scores():
    acquisition = album(tracks_count=10)
    title = f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 10 tracks"
    few = make_release(title, seeders=1, size=100, info_hash="ffff")
    more = make_release(title, seeders=9, size=900, info_hash="eeee")
    smaller_but_more = make_release(title, seeders=9, size=500, info_hash="dddd")
    smaller_hash = make_release(title, seeders=9, size=500, info_hash="cccc")

    selection = choose(
        [few, more, smaller_but_more, smaller_hash], acquisition, Quality.CD
    )
    assert [entry.release for entry in selection.selected] == [
        smaller_hash,
        smaller_but_more,
        more,
        few,
    ]


def test_selection_is_deterministic_for_identical_candidate_sets():
    acquisition = album(tracks_count=10)
    candidates = [
        studio(seeders=5, size=500, info_hash="a"),
        studio(seeders=5, size=500, info_hash="b"),
        make_release(
            f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1]",
            seeders=50,
            size=50,
            info_hash="c",
        ),
    ]

    first = choose(candidates, acquisition, Quality.CD)
    second = choose(candidates, acquisition, Quality.CD)
    reversed_selection = choose(
        list(reversed(candidates)), acquisition, Quality.CD
    )

    assert [entry.release.info_hash for entry in first.selected] == [
        entry.release.info_hash for entry in second.selected
    ]
    assert [entry.release.info_hash for entry in first.selected] == [
        entry.release.info_hash for entry in reversed_selection.selected
    ]
    assert {entry.release.info_hash for entry in first.rejected} == {
        entry.release.info_hash for entry in reversed_selection.rejected
    }


# ---------------------------------------------------------------------------
# search_queries and the run-local cache
# ---------------------------------------------------------------------------


def test_a_hi_res_pack_for_an_alternate_album_is_selectable():
    # Track metadata names the soundtrack, but the only hi-res copy of the
    # recording is on the Papercuts compilation, listed as an alternate.
    wanted = replace(
        track(
            title="New Divide",
            artist="Linkin Park",
            album_name="Transformers: Revenge Of The Fallen The Album",
            year=2009,
        ),
        alternate_albums=("Papercuts",),
    )
    pack = make_release("Linkin Park - Papercuts (2024) [24Bit-96kHz] FLAC")

    selection = choose([pack], wanted, Quality.HIRES_192)

    assert selection.selected
    assert selection.selected[0].release is pack


def test_alternate_albums_are_searched_too():
    wanted = replace(
        track(
            title="New Divide",
            artist="Linkin Park",
            album_name="Transformers: Revenge Of The Fallen The Album",
            year=2009,
        ),
        alternate_albums=("Papercuts",),
    )

    queries = search_queries(wanted)

    assert "Linkin Park Papercuts" in queries
    assert "Linkin Park Transformers: Revenge Of The Fallen The Album" in queries


def test_ampersand_and_the_word_and_name_the_same_album():
    # "808s & Heartbreak" on the platform, "808s and Heartbreak" in the
    # torrent name.
    wanted = track(
        title="Heartless",
        artist="Kanye West",
        album_name="808s & Heartbreak",
        year=2008,
    )
    pack = make_release("Kanye West - 808s and Heartbreak (2008 MP3@320kbps)")

    selection = choose([pack], wanted, Quality.HIRES_192, allow_lossy=True)

    assert selection.selected
    assert selection.selected[0].release is pack


def test_album_pack_credited_to_the_lead_performer_matches_a_joint_credit():
    wanted = track(
        title="Night Crawling (feat. Billy Idol)",
        artist="Miley Cyrus, Billy Idol",
        album_name="Plastic Hearts",
        year=2020,
    )
    pack = make_release("Miley Cyrus - Plastic Hearts (2020) [FLAC 16/44.1]")

    selection = choose([pack], wanted, Quality.HIRES_192)

    assert selection.selected
    assert selection.selected[0].release is pack


def test_lime_torrents_title_without_a_separator_prefers_24bit_webflac():
    # LimeTorrents writes "Artist Album Year FORMAT GROUP" with no hyphen, and
    # calls FLAC "WEBFLAC".  The CD release is healthier, but a 24-bit file is
    # better: the artist prefix must be recognised and the 24-bit depth must
    # outrank the known 16/44.1 release.
    wanted = track(
        title="Night Crawling (feat. Billy Idol)",
        artist="Miley Cyrus, Billy Idol",
        album_name="Plastic Hearts",
        year=2020,
    )
    cd = make_release(
        "Miley Cyrus - Plastic Hearts (2020) FLAC Album [PMEDIA] ⭐️",
        seeders=31,
        size=250_000_000,
    )
    hires = make_release(
        "Miley Cyrus Plastic Hearts 24BIT WEBFLAC 2020 MenInFlac",
        seeders=2,
        size=622_644_428,
    )

    selection = choose([cd, hires], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected
    assert selection.selected[0].release is hires


def test_hyphenated_bit_depth_outranks_a_healthier_cd_release():
    wanted = track()
    cd = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 16/44.1]",
        seeders=100,
    )
    hires = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 24-bit/96 kHz]",
        seeders=1,
    )

    selection = choose([cd, hires], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected
    assert selection.selected[0].release is hires


def test_44_shorthand_hires_spec_outranks_a_healthier_cd_release():
    wanted = track()
    cd = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 16/44.1]",
        seeders=100,
    )
    hires = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [Flac 24 44]",
        seeders=1,
    )

    selection = choose([cd, hires], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected
    assert selection.selected[0].release is hires


def test_unknown_codec_release_with_a_24bit_depth_outranks_cd():
    # The torrent name names a 24-bit depth but omits the codec token
    # ("[24bit Hi Res]").  It cannot be lossy and cannot be CD, so it must
    # not rank below a known 16/44.1 release; the importer probes the bytes.
    wanted = track()
    cd = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [FLAC 16/44.1]",
        seeders=100,
    )
    hires = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [24bit Hi Res]",
        seeders=1,
    )

    selection = choose([cd, hires], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected
    assert selection.selected[0].release is hires
    assert selection.selected[0].quality is Quality.HIRES_96


def test_unknown_codec_hires_release_respects_a_cd_ceiling():
    wanted = track()
    hires = make_release(
        "Pink Floyd - The Dark Side of the Moon (1973) [24bit Hi Res]",
        seeders=1,
    )

    selection = choose([hires], wanted, Quality.CD)

    assert not selection.selected
    assert selection.rejected[0].reason == CEILING


def test_lime_torrents_double_space_title_matches_the_album():
    wanted = track(
        title="Night Crawling (feat. Billy Idol)",
        artist="Miley Cyrus, Billy Idol",
        album_name="Plastic Hearts",
        year=2020,
    )
    pack = make_release(
        "Miley Cyrus  Plastic Hearts (2020) FLAC Album [PMEDIA] ⭐️"
    )

    selection = choose([pack], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected


def test_hires_descriptor_in_an_album_bracket_does_not_hide_the_album():
    # LimeTorrents writes "Artist Year Album (MORA Hi Res) [FLAC ...]".  The
    # Hi-Res marker describes the master, not the album name; leaving it in
    # the release album made the album gate reject the only 24-bit source.
    wanted = track(
        title="I Fell In Love With The Devil",
        artist="Avril Lavigne",
        album_name="Head Above Water",
        year=2019,
    )
    pack = make_release(
        "Avril Lavigne  2019  Head Above Water (MORA Hi Res) "
        "[FLAC 44 1khz24bit]",
        seeders=7,
    )

    selection = choose([pack], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected
    assert selection.selected[0].release is pack
    assert selection.selected[0].quality is Quality.HIRES_96


def test_curly_uploader_tag_in_an_album_name_does_not_hide_the_album():
    # TPB writes "Artist - Album (Flac) Year {Uploader}".  The brace tag
    # names the uploader, not the album; leaving it in the release album
    # made the album gate reject a well-seeded FLAC pack.
    wanted = track(
        title="Angel",
        artist="Theory of a Deadman",
        album_name="Savages",
        year=2014,
    )
    pack = make_release(
        "Theory Of A Deadman - Savages (Flac) 2014 {The.Pheonix}",
        seeders=12,
    )

    selection = choose([pack], wanted, Quality.HIRES_192)

    assert selection.selected, selection.rejected
    assert selection.selected[0].release is pack


def test_album_queries_include_cleaned_and_year_variants():
    acquisition = album(
        title=f"{ALBUM} (Remastered)", year=YEAR, tracks_count=10
    )

    queries = search_queries(acquisition)
    assert queries[0] == f"{ARTIST} {ALBUM} (Remastered)"
    assert f"{ARTIST} {ALBUM}" in queries
    assert f"{ARTIST} {ALBUM} {YEAR}" in queries
    assert len(queries) == len({query.casefold() for query in queries})


def test_track_queries_include_title_variants_and_the_album():
    wanted = track(title="Money - 2011 Remastered Version")

    queries = search_queries(wanted)
    assert f"{ARTIST} Money - 2011 Remastered Version" in queries
    assert f"{ARTIST} Money" in queries
    assert f"{ARTIST} {ALBUM}" in queries


def test_a_leading_article_is_also_searched_without_it():
    # The only lossless "The Sound of Madness" pack is listed as
    # "Shinedown - Sound of madness [2008] [FLAC]"; the platform metadata
    # keeps the article, so both spellings must be queried.
    wanted = track(title="Second Chance", album_name="The Sound of Madness")

    queries = search_queries(wanted)

    assert f"{ARTIST} The Sound of Madness" in queries
    assert f"{ARTIST} Sound of Madness" in queries
    # The exact form stays first: it is the more specific query.
    assert queries.index(f"{ARTIST} The Sound of Madness") < queries.index(
        f"{ARTIST} Sound of Madness"
    )


def test_track_without_album_does_not_invent_a_pack_query():
    wanted = track(title="Money", album_name=None)

    queries = search_queries(wanted)
    assert queries
    assert all(query.startswith(f"{ARTIST} Money") for query in queries)
    assert len(queries) == len({query.casefold() for query in queries})


def test_joint_credit_also_searches_the_lead_performer():
    # Spotify writes "Miley Cyrus, Billy Idol"; the album pack is credited to
    # "Miley Cyrus" alone, so the joint string alone finds nothing.
    wanted = track(
        title="Night Crawling (feat. Billy Idol)",
        artist="Miley Cyrus, Billy Idol",
        album_name="Plastic Hearts",
    )

    queries = search_queries(wanted)

    assert "Miley Cyrus, Billy Idol Plastic Hearts" in queries
    assert "Miley Cyrus Plastic Hearts" in queries
    assert "Miley Cyrus Night Crawling (feat. Billy Idol)" in queries


def test_a_comma_inside_one_name_keeps_the_exact_query_first():
    # "Tyler, The Creator" is one artist, not a joint credit: the exact query
    # must stay, even though a lead-name variant is added as well.
    wanted = track(
        title="EARFQUAKE",
        artist="Tyler, The Creator",
        album_name="IGOR",
    )

    queries = search_queries(wanted)

    assert queries[0] == "Tyler, The Creator EARFQUAKE"
    assert len(queries) == len({query.casefold() for query in queries})


def test_candidate_cache_keys_on_normalized_query():
    cache = CandidateCache()
    releases = (studio(),)

    assert cache.get("Album (Remastered)") is None
    cache.put("Album (Remastered)", releases)

    assert cache.get("album remastered") == releases
    assert "ALBUM-REMASTERED" in cache
    assert len(cache) == 1


def test_lossless_category_makes_a_codec_less_scene_name_selectable():
    wanted = track(
        title="Heartless",
        artist="Kanye West",
        album_name="808s & Heartbreak",
        year=2008,
    )
    pack = make_release(
        "Kanye West - 2008 - 808s & Heartbreak-PatruDoi",
        seeders=4,
        categories=("3040",),
        size=292_000_000,
    )
    mp3 = make_release(
        "Kanye West - 808s & Heartbreak (2008) Mp3 320kbps [PMEDIA]",
        seeders=7,
        size=130_000_000,
    )

    selection = choose([mp3, pack], wanted, Quality.HIRES_192)

    assert selection.selected
    assert selection.selected[0].release is pack
    assert any(entry.reason == LOSSY for entry in selection.rejected)


def test_year_prefixed_24_192_vinyl_outranks_a_24_48_web_flac():
    wanted = track(
        title="Numb",
        artist="Linkin Park",
        album_name="Meteora",
        year=2003,
    )
    vinyl = make_release(
        "2003 Linkin Park Meteora [German Vinyl 24 192 FLAC][marmalin]",
        seeders=1,
        categories=("3040",),
        size=1_620_000_000,
    )
    web = make_release(
        "Linkin Park - Meteora (2003) [FLAC 24-48]",
        seeders=125,
        size=700_000_000,
    )

    selection = choose([web, vinyl], wanted, Quality.HIRES_192)

    assert selection.selected[0].release is vinyl
    assert selection.selected[0].quality is Quality.HIRES_192


def test_bare_24_96_spec_with_a_lossless_category_is_hires():
    wanted = track(
        title="Numb",
        artist="Linkin Park",
        album_name="Meteora",
        year=2003,
    )
    deluxe = make_release(
        "Linkin Park - Meteora (Deluxe Version) [24-96]",
        seeders=8,
        categories=("3040",),
        size=900_000_000,
    )

    selection = choose([deluxe], wanted, Quality.HIRES_192)

    assert selection.selected
    assert selection.selected[0].quality is Quality.HIRES_96


def test_higher_sample_rate_refines_the_same_hires_tier():
    # 24/48 and 24/96 are the same Quality tier, but 96 kHz is the better
    # master.  The 24/96 anniversary edition has a worse year match, so it
    # must win on sample rate rather than lose to the original 24/48 copy.
    wanted = track(
        title="Numb",
        artist="Linkin Park",
        album_name="Meteora",
        year=2003,
    )
    original = make_release(
        "Linkin Park - Meteora (2003) [FLAC 24-48]",
        seeders=125,
        size=700_000_000,
    )
    anniversary = make_release(
        "Linkin Park - Meteora 20th Anniversary Edition (6CD) (2023) [24Bit-96kHz] FLAC",
        seeders=20,
        size=1_400_000_000,
    )

    selection = choose([original, anniversary], wanted, Quality.HIRES_192)

    assert selection.selected[0].release is anniversary
    assert selection.selected[0].quality is Quality.HIRES_96


def test_192_still_outranks_96_inside_hires():
    wanted = track(
        title="Numb",
        artist="Linkin Park",
        album_name="Meteora",
        year=2003,
    )
    vinyl = make_release(
        "[Vinyl 24-192 FLAC] Linkin Park - Meteora",
        seeders=1,
        size=1_600_000_000,
    )
    anniversary = make_release(
        "Linkin Park - Meteora 20th Anniversary Edition (6CD) (2023) [24Bit-96kHz] FLAC",
        seeders=20,
        size=1_400_000_000,
    )

    selection = choose([anniversary, vinyl], wanted, Quality.HIRES_192)

    assert selection.selected[0].release is vinyl


def test_hires_without_a_rate_uses_the_96k_rung_and_beats_24_48():
    wanted = track(
        title="Numb",
        artist="Linkin Park",
        album_name="Meteora",
        year=2003,
    )
    deluxe = make_release(
        "Linkin Park - Meteora [Deluxe Version] [2003] [2016] "
        "[Hi-Res] [FLAC-24Bit]-Sc4r3cr0w",
        seeders=69,
        size=1_020_000_000,
    )
    original = make_release(
        "Linkin Park - Meteora (2003) [FLAC 24-48]",
        seeders=125,
        size=700_000_000,
    )

    selection = choose([original, deluxe], wanted, Quality.HIRES_192)

    assert selection.selected[0].release is deluxe
    assert selection.selected[0].quality is Quality.HIRES_96


def test_genre_suffix_does_not_hide_the_album():
    # The live 25-seeder Black Anima release parses its album as
    # "Black Anima Gothic Metal" without the parser's genre-tail rule.
    wanted = track(
        title="Reckless",
        artist="Lacuna Coil",
        album_name="Black Anima (Bonus Tracks Version)",
        year=2019,
    )
    release = make_release(
        "Lacuna Coil - Black Anima (2019 FLAC) Gothic Metal", seeders=25
    )

    selection = choose([release], wanted, Quality.HIRES_192)

    assert selection.best is release


def test_unknown_format_release_reaches_selection_for_post_download_probe():
    # The image pack advertises no format in its title.  It must reach
    # selection; the importer probes the bytes and reclassifies them.
    wanted = track(
        title="Burning Bridges",
        artist="Delain",
        album_name="Apocalypse & Chill",
        year=2020,
    )
    release = make_release(
        "Delain  Apocalypse   Chill [Napalm  NPR 911 DP  Replica] (2020)",
        seeders=1,
    )

    selection = choose([release], wanted, Quality.HIRES_192)

    assert selection.best is release


# ---------------------------------------------------------------------------
# Issue #92: duck-typed track acquisitions work with album-pack fallback
# ---------------------------------------------------------------------------


def test_choose_album_pack_fallback_with_duck_typed_track_acquisition():
    wanted = SimpleNamespace(
        title="Song",
        artist=ARTIST,
        album=ALBUM,
        duration_seconds=180,
        alternate_albums=(),
    )
    pack = make_release(
        f"{ARTIST} - {ALBUM} ({YEAR}) [FLAC 16/44.1] 10 tracks"
    )

    selection = choose([pack], wanted, Quality.CD)

    assert selection.best is pack


def test_choose_does_not_require_a_dataclass_acquisition():
    wanted = SimpleNamespace(
        title="Song",
        artist=ARTIST,
        album=ALBUM,
        duration_seconds=180,
        alternate_albums=(),
    )
    release = Release(title=f"{ARTIST} - {ALBUM} [FLAC 16/44.1]", quality=Quality.CD)

    selection = choose([release], wanted, Quality.CD)

    assert selection.selected == () or selection.selected[0].release is release
