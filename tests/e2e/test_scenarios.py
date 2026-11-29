"""Offline end-to-end scenarios for the torrent acquisition backend.

Every test drives the real ``cli.main`` against generated audio, the JSON
metadata fixtures and two loopback HTTP fakes.  The suite never downloads a
torrent, never contacts Prowlarr/Jackett/qBittorrent and never needs an
account.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

HERE = Path(__file__).parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from support import (  # noqa: E402
    ALBUM_HASH,
    CD_HASH,
    COMPLETE_HASH,
    DEEZER_ARTIST_URL,
    FIRST_LIGHT_HASH,
    HIRES_HASH,
    LOSSY_HASH,
    PARTIAL_HASH,
    QOBUZ_ALBUM_URL,
    RAR_HASH,
    SECOND_WAVE_HASH,
    SINGLE_HASH,
    SPOTIFY_PLAYLIST_URL,
    TIDAL_TRACK_URL,
    ZIP_HASH,
    TorrentFixture,
    rar_bytes,
    release_feed,
    tagged_flac,
    tagged_mp3,
    zip_bytes,
)
from qobuz_downloader.queue._model import State  # noqa: E402


def _album_tracks(harness):
    return [harness.tracks[title] for title in ("Opening", "Midnight", "Home")]


def _artist_tracks(harness, title, names):
    return [
        next(
            track
            for track in harness.tracks.values()
            if track.album == title and track.title == name
        )
        for name in names
    ]


def _flac_files(tracks, *, bit_depth: int = 16, sample_rate: int = 44_100):
    return {
        f"{track.track_number:02d}. {track.title}.flac": tagged_flac(
            track, bit_depth=bit_depth, sample_rate=sample_rate
        )
        for track in tracks
    }


def _assert_only_fake_hosts(harness) -> None:
    assert harness.fake_hosts() == harness.expected_fake_hosts()


# ---------------------------------------------------------------------------
# 1. Single track
# ---------------------------------------------------------------------------


def test_single_track_url_imports_tags_and_lyrics(harness):
    harness.serve("Aurora Skies", "single_track_flac.xml")
    track = harness.tracks["Aurora Skies"]
    harness.register(
        SINGLE_HASH,
        TorrentFixture(
            "Aurora Skies",
            {"01. Aurora Skies.flac": tagged_flac(track)},
        ),
    )

    result = harness.run(TIDAL_TRACK_URL, args=["--quality", "cd"])

    assert result.code == 0
    path = harness.library / "01. Aurora Skies - Nova Vale.flac"
    assert path.exists()
    audio = FLAC(str(path))
    assert audio["title"] == ["Aurora Skies"]
    assert audio["artist"] == ["Nova Vale"]
    assert audio["album"] == ["Aurora Skies"]
    assert audio["albumartist"] == ["Nova Vale"]
    assert audio["tracknumber"] == ["1"]
    assert path.with_suffix(".lrc").read_text(encoding="utf-8") == (
        "[00:00.00] Aurora Skies\n"
    )

    assert (
        "done: Nova Vale - Aurora Skies (16/44.1, from Fake Indexer)"
        in result.stdout
    )
    assert (
        "summary: 1 done, 0 unmatched, 0 failed, 0 skipped, 0 deferred"
        in result.stdout
    )
    occurrences, _ = harness.snapshot()
    assert len(occurrences) == 1
    assert occurrences[0].status is State.COMPLETE
    assert harness.added_hashes == [SINGLE_HASH]
    assert harness.deleted_hashes == [SINGLE_HASH]
    assert harness.qbittorrent.delete_requests[0]["delete_files"] is True
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 2. Album pack
# ---------------------------------------------------------------------------


def test_album_url_imports_every_track_from_one_pack(harness):
    harness.serve("Night Drive", "album_flac.xml")
    tracks = _album_tracks(harness)
    harness.register(
        ALBUM_HASH, TorrentFixture("Night Drive", _flac_files(tracks))
    )

    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 0
    expected = {
        harness.library / "Night Drive" / f"0{number}. {title} - Nova Vale.flac"
        for number, title in enumerate(
            ("Opening", "Midnight", "Home"), start=1
        )
    }
    assert set(harness.audio_files()) == expected
    for title, number in (
        ("Opening", 1),
        ("Midnight", 2),
        ("Home", 3),
    ):
        path = harness.library / "Night Drive" / (
            f"0{number}. {title} - Nova Vale.flac"
        )
        audio = FLAC(str(path))
        assert audio["title"] == [title]
        assert audio["tracknumber"] == [str(number)]
        assert audio["album"] == ["Night Drive"]
        assert path.with_suffix(".lrc").exists()

    assert result.stdout.count("done:") == 3
    assert "from Fake Indexer" in result.stdout
    occurrences, _ = harness.snapshot()
    assert len(occurrences) == 3
    assert all(item.status is State.COMPLETE for item in occurrences)
    assert harness.added_hashes == [ALBUM_HASH]
    assert harness.deleted_hashes == [ALBUM_HASH]
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 3. Playlist with a repeated track
# ---------------------------------------------------------------------------


def test_playlist_repeated_track_downloads_album_once(harness):
    harness.serve("Night Drive", "album_flac.xml")
    tracks = _album_tracks(harness)
    harness.register(
        ALBUM_HASH, TorrentFixture("Night Drive", _flac_files(tracks))
    )

    result = harness.run(SPOTIFY_PLAYLIST_URL, args=["--quality", "cd"])

    assert result.code == 0
    occurrences, _ = harness.snapshot()
    assert len(occurrences) == 3
    assert all(item.status is State.COMPLETE for item in occurrences)
    openings = [
        item for item in occurrences if item.track.title == "Opening"
    ]
    assert len(openings) == 2
    assert openings[0].imported_path == openings[1].imported_path
    assert len(harness.audio_files()) == 2
    assert result.stdout.count("done:") == 3
    assert harness.added_hashes == [ALBUM_HASH]
    assert harness.deleted_hashes == [ALBUM_HASH]
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 4. Artist with two albums
# ---------------------------------------------------------------------------


def test_artist_url_acquires_each_album_once(harness):
    harness.serve("First Light", "artist_first_light.xml")
    harness.serve("Second Wave", "artist_second_wave.xml")
    first_tracks = _artist_tracks(
        harness, "First Light", ("Dawn", "Dusk")
    )
    second_tracks = _artist_tracks(
        harness, "Second Wave", ("Tide", "Undertow")
    )
    harness.register(
        FIRST_LIGHT_HASH,
        TorrentFixture("First Light", _flac_files(first_tracks)),
    )
    harness.register(
        SECOND_WAVE_HASH,
        TorrentFixture("Second Wave", _flac_files(second_tracks)),
    )

    result = harness.run(DEEZER_ARTIST_URL, args=["--quality", "cd"])

    assert result.code == 0
    assert set(harness.added_hashes) == {
        FIRST_LIGHT_HASH,
        SECOND_WAVE_HASH,
    }
    assert len(harness.added_hashes) == 2
    assert set(harness.deleted_hashes) == {
        FIRST_LIGHT_HASH,
        SECOND_WAVE_HASH,
    }
    occurrences, _ = harness.snapshot()
    assert len(occurrences) == 4
    assert all(item.status is State.COMPLETE for item in occurrences)
    assert {
        path.relative_to(harness.library).parts[0]
        for path in harness.audio_files()
    } == {"First Light", "Second Wave"}
    assert result.stdout.count("done:") == 4
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 5. CD request prefers 16/44.1 over 24/96
# ---------------------------------------------------------------------------


def test_cd_request_prefers_16_44_over_24_96(harness):
    harness.serve("Night Drive", "quality_both.xml")
    tracks = _album_tracks(harness)
    harness.register(
        CD_HASH, TorrentFixture("Night Drive", _flac_files(tracks))
    )
    harness.register(
        HIRES_HASH,
        TorrentFixture(
            "Night Drive",
            _flac_files(tracks, bit_depth=24, sample_rate=96_000),
        ),
    )

    result = harness.run(
        QOBUZ_ALBUM_URL, args=["--quality", "cd", "--verbose"]
    )

    assert result.code == 0
    assert harness.added_hashes == [CD_HASH]
    path = harness.library / "Night Drive" / "01. Opening - Nova Vale.flac"
    audio = FLAC(str(path))
    assert audio.info.bits_per_sample == 16
    assert audio.info.sample_rate == 44_100
    assert "16/44.1" in result.stdout
    assert (
        "rejected: Nova Vale - Night Drive (2020) [FLAC 24-96]"
        " (only above quality ceiling (needs --allow-better))"
    ) in result.stderr
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 6. --allow-better accepts 24/96
# ---------------------------------------------------------------------------


def test_allow_better_accepts_hires_when_it_is_the_only_release(harness):
    harness.serve("Night Drive", "quality_hires_only.xml")
    tracks = _album_tracks(harness)
    harness.register(
        HIRES_HASH,
        TorrentFixture(
            "Night Drive",
            _flac_files(tracks, bit_depth=24, sample_rate=96_000),
        ),
    )

    result = harness.run(
        QOBUZ_ALBUM_URL,
        args=["--quality", "cd", "--allow-better"],
    )

    assert result.code == 0
    assert harness.added_hashes == [HIRES_HASH]
    path = harness.library / "Night Drive" / "01. Opening - Nova Vale.flac"
    audio = FLAC(str(path))
    assert audio.info.bits_per_sample == 24
    assert audio.info.sample_rate == 96_000
    assert "24/96" in result.stdout
    assert "above requested cd (--allow-better)" in result.stdout
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 7. Lossy-only
# ---------------------------------------------------------------------------


def test_lossy_only_is_unmatched_then_imported_with_allow_lossy(harness):
    harness.serve("Aurora Skies", "lossy_only.xml")
    track = harness.tracks["Aurora Skies"]
    harness.register(
        LOSSY_HASH,
        TorrentFixture(
            "Aurora Skies", {"01. Aurora Skies.mp3": tagged_mp3(track)}
        ),
    )

    first = harness.run(TIDAL_TRACK_URL, args=["--quality", "cd"])

    assert first.code == 1
    assert (
        "unmatched: Nova Vale - Aurora Skies"
        " (only lossy (needs --allow-lossy))"
    ) in first.stderr
    occurrences, _ = harness.snapshot()
    assert occurrences[0].status is State.UNMATCHED
    assert harness.added_hashes == []
    assert harness.audio_files() == []

    second = harness.run(
        TIDAL_TRACK_URL, args=["--quality", "cd", "--allow-lossy"]
    )

    assert second.code == 0
    assert harness.added_hashes == [LOSSY_HASH]
    path = harness.library / "01. Aurora Skies - Nova Vale.mp3"
    assert path.exists()
    audio = MP3(str(path))
    assert audio.tags["TIT2"].text[0] == "Aurora Skies"
    assert audio.tags["TPE1"].text[0] == "Nova Vale"
    assert path.with_suffix(".lrc").read_text(encoding="utf-8") == (
        "[00:00.00] Aurora Skies\n"
    )
    assert "MP3" in second.stdout
    assert "below requested cd" in second.stdout
    occurrences, _ = harness.snapshot()
    assert occurrences[0].status is State.COMPLETE
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 8. Exact taxonomy reasons
# ---------------------------------------------------------------------------


def test_no_seeders_reports_exact_reason(harness):
    harness.serve("Night Drive", "no_seeders.xml")

    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 1
    assert result.stderr.count("(no seeders)") == 3
    occurrences, _ = harness.snapshot()
    assert len(occurrences) == 3
    assert all(item.status is State.UNMATCHED for item in occurrences)
    assert harness.added_hashes == []


def test_no_release_reports_exact_reason(harness):
    # No route registered: the fake indexer serves a valid empty RSS feed.
    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 1
    assert result.stderr.count("(no release found)") == 3
    occurrences, _ = harness.snapshot()
    assert all(item.status is State.UNMATCHED for item in occurrences)
    assert harness.added_hashes == []


def test_indexer_error_reports_exact_reason(harness):
    harness.torznab.fail_search_status = 500

    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 1
    assert "failed:" in result.stderr
    assert "indexer error" in result.stderr
    occurrences, _ = harness.snapshot()
    assert all(item.status is State.FAILED for item in occurrences)
    assert harness.added_hashes == []


# ---------------------------------------------------------------------------
# 9. Resume after add
# ---------------------------------------------------------------------------


def test_resume_reattaches_without_adding_twice(harness):
    harness.serve("Aurora Skies", "single_track_flac.xml")
    track = harness.tracks["Aurora Skies"]
    harness.register(
        SINGLE_HASH,
        TorrentFixture(
            "Aurora Skies",
            {"01. Aurora Skies.flac": tagged_flac(track)},
        ),
    )
    harness.qbittorrent.auto_complete = False
    harness.completion_timeout = 0.05

    interrupted = harness.run(TIDAL_TRACK_URL, args=["--quality", "cd"])

    assert interrupted.code == 1
    assert "download failed" in interrupted.stderr
    assert harness.added_hashes == [SINGLE_HASH]
    assert harness.audio_files() == []

    harness.qbittorrent.complete(SINGLE_HASH)
    resumed = harness.run(TIDAL_TRACK_URL, args=["--quality", "cd"])

    assert resumed.code == 0
    assert harness.added_hashes == [SINGLE_HASH]
    assert "reattached to existing torrent" in resumed.stderr
    assert (harness.library / "01. Aurora Skies - Nova Vale.flac").exists()
    occurrences, _ = harness.snapshot()
    assert occurrences[0].status is State.COMPLETE
    assert harness.deleted_hashes == [SINGLE_HASH]
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# 10. Partial album pack
# ---------------------------------------------------------------------------


def test_partial_pack_retries_missing_track_on_second_release(harness):
    harness.serve("Night Drive", "partial_and_complete.xml")
    tracks = _album_tracks(harness)
    harness.register(
        PARTIAL_HASH,
        TorrentFixture("Night Drive", _flac_files(tracks[:2])),
    )
    harness.register(
        COMPLETE_HASH,
        TorrentFixture("Night Drive", _flac_files(tracks)),
    )

    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 0
    assert harness.added_hashes == [PARTIAL_HASH, COMPLETE_HASH]
    assert harness.deleted_hashes == [PARTIAL_HASH, COMPLETE_HASH]
    occurrences, _ = harness.snapshot()
    assert len(occurrences) == 3
    assert all(item.status is State.COMPLETE for item in occurrences)
    assert result.stdout.count("done:") == 3
    assert "fallback release" in result.stdout
    assert (harness.library / "Night Drive" / "03. Home - Nova Vale.flac").exists()
    _assert_only_fake_hosts(harness)


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------


def test_zip_archive_pack_is_extracted_and_imported(harness):
    harness.serve("Night Drive", "archive_zip.xml")
    tracks = _album_tracks(harness)
    harness.register(
        ZIP_HASH,
        TorrentFixture(
            "Night Drive",
            {"Night Drive.zip": zip_bytes(_flac_files(tracks))},
        ),
    )

    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 0
    assert len(harness.audio_files()) == 3
    assert all(item.status is State.COMPLETE for item in harness.snapshot()[0])
    assert harness.added_hashes == [ZIP_HASH]
    _assert_only_fake_hosts(harness)


@pytest.mark.skipif(
    shutil.which("rar") is None,
    reason="the rar tool is not installed",
)
def test_rar_archive_pack_is_extracted_when_tooling_exists(harness):
    harness.torznab.serve(
        "Night Drive",
        release_feed(
            "Nova Vale - Night Drive (2020) [FLAC 16-44] 3 tracks",
            RAR_HASH,
        ),
    )
    tracks = _album_tracks(harness)
    harness.register(
        RAR_HASH,
        TorrentFixture(
            "Night Drive",
            {"Night Drive.rar": rar_bytes(_flac_files(tracks))},
        ),
    )

    result = harness.run(QOBUZ_ALBUM_URL, args=["--quality", "cd"])

    assert result.code == 0
    assert len(harness.audio_files()) == 3
    assert all(item.status is State.COMPLETE for item in harness.snapshot()[0])
    _assert_only_fake_hosts(harness)
