"""Offline tests for the torrent CLI.

Every dependency at the network boundary is faked: metadata adapters,
Torznab indexer, qBittorrent client and importer.  A temporary SQLite queue
exercises the real persistence and planning code.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from pathlib import Path

import pytest
import httpx

from jukebox import cli
from jukebox.deezer._search import enrich_occurrences as deezer_enrich_occurrences
from jukebox.domain import Album, Playlist, Quality, Release, Track
from jukebox.intake import AlbumTracks, FakePlatform, IntakeItem
from jukebox.queue import SqliteQueue
from jukebox.queue._model import Candidate, OccurrenceKind, State, WantedOccurrence
from jukebox.torrent import (
    ImportedTrack,
    ImportResult,
    IndexerError,
    TorrentHandle,
    TorrentComplete,
)

SPOTIFY_ALBUM = "https://open.spotify.com/album/1ATL5GLyefJaxhQzSPVrLX"
SPOTIFY_TRACK = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
SPOTIFY_PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
SPOTIFY_ARTIST = "https://open.spotify.com/artist/06HL4z0CvFAxyc27GXpf02"


@pytest.fixture(autouse=True)
def _restore_logging():
    """The CLI configures global log levels; do not leak them into other tests."""

    names = ("httpx", "httpcore", "httpcore.connection", "httpcore.http11")
    saved = {name: logging.getLogger(name).level for name in names}
    root = logging.getLogger()
    root_level = root.level
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)
    root.setLevel(root_level)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeIndexer:
    def __init__(self, releases=(), *, error=None, caps_error=None):
        self.releases = list(releases)
        self.error = error
        self.caps_error = caps_error
        self.calls: list[str] = []
        self.caps_calls = 0
        self.closed = False

    def caps(self):
        self.caps_calls += 1
        if self.caps_error is not None:
            raise self.caps_error

    def search(self, query, categories=None, limit=None):
        self.calls.append(query)
        if self.error is not None:
            raise self.error
        return list(self.releases)

    def close(self):
        self.closed = True


class FakeStatus:
    def __init__(self, progress=0.42, speed=1_234_567, state="downloading"):
        self.progress = progress
        self.download_speed = speed
        self.state = state


class FakeClient:
    def __init__(self):
        self.added = []
        self.removed = []
        self.waits = 0
        self.version_calls = 0
        self.closed = False
        self.statuses: dict[str, FakeStatus] = {}

    def version(self):
        self.version_calls += 1
        return "v4.6.0"

    def add(self, source, *, save_path=None, **kwargs):
        self.added.append((source, save_path))
        info_hash = getattr(source, "info_hash", None) or (
            hashlib.sha1(str(getattr(source, "value", source)).encode()).hexdigest()
        )
        self.statuses[info_hash] = FakeStatus()
        return TorrentHandle(
            info_hash=info_hash,
            name="Album",
            save_path=Path(save_path) if save_path else None,
        )

    def status(self, info_hash):
        return self.statuses.get(info_hash, FakeStatus())

    def wait(self, info_hash):
        self.waits += 1
        return TorrentComplete(
            info_hash=info_hash,
            content_path=Path("/fake/downloads/content"),
            save_path=Path("/fake/downloads"),
            name="Album",
            files=(),
        )

    def remove(self, info_hash, *, delete_files=False):
        self.removed.append((info_hash, delete_files))

    def close(self):
        self.closed = True


class FakeImporter:
    def __init__(self, quality=Quality.CD):
        self.quality = quality
        self.calls = []

    def import_torrent(
        self, complete, occurrences, *, quality=None, allow_better=False
    ):
        occurrences = list(occurrences)
        self.calls.append((complete, occurrences, quality, allow_better))
        return ImportResult(
            imported=tuple(
                ImportedTrack(
                    occurrence.key,
                    f"/fake/library/{occurrence.track.title}.flac",
                    self.quality,
                )
                for occurrence in occurrences
            )
        )


# ---------------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------------


def track(
    native_id: str,
    *,
    title: str,
    album: str | None = "Album",
    number: int = 1,
    artist: str = "Artist",
    album_artist: str = "Artist",
) -> Track:
    return Track(
        id=native_id,
        title=title,
        artist=artist,
        album=album,
        track_number=number,
        duration_seconds=200,
        album_artist=album_artist,
        platform="spotify",
        native_id=native_id,
        year=2020,
        disc_number=1,
        cover_url=f"https://cover.example/{native_id}.jpg",
    )


def spotify_album_platform(
    count: int = 2, *, album_id: str = "1ATL5GLyefJaxhQzSPVrLX"
) -> FakePlatform:
    tracks = [
        track(
            f"track{number}",
            title=f"Track {number}",
            album="Album",
            number=number,
        )
        for number in range(1, count + 1)
    ]
    album = Album(
        id=album_id,
        title="Album",
        artist="Artist",
        album_artist="Artist",
        tracks_count=count,
        year=2020,
        platform="spotify",
        native_id=album_id,
    )
    return FakePlatform(
        "spotify",
        albums={album_id: album},
        album_tracks={album_id: tracks},
    )


def spotify_track_platform() -> FakePlatform:
    native = "4uLU6hMCjMI75M1A2tKUQC"
    return FakePlatform(
        "spotify",
        tracks={native: track(native, title="Single")},
    )


def release(
    title: str,
    *,
    info_hash: str | None = None,
    seeders: int = 10,
) -> Release:
    return Release(
        title=title,
        indexer="FakeIndexer",
        info_hash=info_hash or hashlib.sha1(title.encode()).hexdigest(),
        magnet_url=f"magnet:?xt=urn:btih:{hashlib.sha1(title.encode()).hexdigest()}",
        size=1_000_000,
        seeders=seeders,
    )


def configure_env(monkeypatch, **values):
    for name in (
        "TORRENT_INDEXER_URL",
        "TORRENT_INDEXER_API_KEY",
        "TORRENT_INDEXER_CATEGORIES",
        "TORRENT_INDEXER_TIMEOUT",
        "QBITTORRENT_URL",
        "QBITTORRENT_USERNAME",
        "QBITTORRENT_PASSWORD",
        "QBITTORRENT_API_KEY",
        "QBITTORRENT_CATEGORY",
        "QBITTORRENT_SAVE_PATH",
        "QBITTORRENT_STALL_TIMEOUT",
        "QBITTORRENT_COMPLETION_TIMEOUT",
        "SPOTIFY_CLIENT_ID",
        "SPOTIFY_CLIENT_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = {
        "TORRENT_INDEXER_URL": "http://indexer.local/api",
        "TORRENT_INDEXER_API_KEY": "indexer-key",
        "QBITTORRENT_URL": "http://qbit.local:8080",
        "QBITTORRENT_USERNAME": "admin",
        "QBITTORRENT_PASSWORD": "secret",
    }
    defaults.update(values)
    for name, value in defaults.items():
        if value is None:
            continue
        monkeypatch.setenv(name, value)


def wire(
    monkeypatch,
    *,
    platform: FakePlatform,
    indexer: FakeIndexer,
    client: FakeClient | None = None,
    importer: FakeImporter | None = None,
) -> dict:
    captured: dict = {}
    monkeypatch.setattr(cli, "build_platforms", lambda: {"spotify": platform})

    def build_indexer(settings):
        captured["indexer_settings"] = settings
        return indexer

    monkeypatch.setattr(cli, "build_indexer", build_indexer)

    if client is not None:
        def build_client(settings):
            captured["client_settings"] = settings
            return client

        monkeypatch.setattr(cli, "build_client", build_client)
    if importer is not None:
        monkeypatch.setattr(cli, "build_importer", lambda args, naming: importer)
    return captured


def wanted_rows(db: Path) -> dict[str, str]:
    connection = sqlite3.connect(db)
    try:
        return dict(connection.execute("SELECT key, status FROM wanted"))
    finally:
        connection.close()


def test_build_platforms_constructs_all_four_adapters(monkeypatch):
    built: list[str] = []

    def factory(name):
        def make(*args, **kwargs):
            built.append(name)
            return object()

        return make

    for name in ("make_spotify", "QobuzMetadata", "DeezerMetadata", "TidalMetadata"):
        monkeypatch.setattr(cli, name, factory(name))

    platforms = cli.build_platforms({})

    assert set(platforms) == {"spotify", "qobuz", "deezer", "tidal"}
    assert set(built) == {"make_spotify", "QobuzMetadata", "DeezerMetadata", "TidalMetadata"}


# ---------------------------------------------------------------------------
# Argument parsing and configuration precedence
# ---------------------------------------------------------------------------


def test_parser_accepts_the_torrent_surface():
    args = cli._parser().parse_args(
        [
            SPOTIFY_ALBUM,
            "--quality",
            "cd",
            "--allow-lossy",
            "--allow-better",
            "--min-seeders",
            "4",
            "--limit",
            "2",
            "--max-parallel",
            "3",
            "--keep-torrents",
            "--dry-run",
            "--no-lyrics",
            "--verbose",
        ]
    )

    assert args.urls == [SPOTIFY_ALBUM]
    assert args.quality == "cd"
    assert args.allow_lossy and args.allow_better and args.keep_torrents
    assert args.dry_run and args.no_lyrics and args.verbose
    assert (args.min_seeders, args.limit, args.max_parallel) == (4, 2, 3)
    # Removed streaming flags must stay removed.
    assert not hasattr(args, "source")
    assert not hasattr(args, "tidal")


def test_parser_defaults_match_the_ticket():
    args = cli._parser().parse_args([])

    assert args.quality == "hires"
    assert args.min_seeders == 1
    assert args.max_parallel == 3
    assert args.limit is None
    assert args.keep_torrents is False
    assert args.dry_run is False


def test_max_parallel_is_bounded(capsys):
    assert cli.main(["--max-parallel", "0"]) == 2
    assert "at least 1" in capsys.readouterr().err

    assert cli.main(["--max-parallel", "999"]) == 2
    assert "at most" in capsys.readouterr().err


def test_indexer_flags_override_environment():
    args = cli._parser().parse_args(
        [
            "--indexer-url",
            "http://flag-indexer/api",
            "--indexer-api-key",
            "flag-key",
            "--indexer-categories",
            "3000,3040",
            "--indexer-timeout",
            "12",
        ]
    )
    settings = cli.indexer_settings(
        args,
        {
            "TORRENT_INDEXER_URL": "http://env-indexer/api",
            "TORRENT_INDEXER_API_KEY": "env-key",
            "TORRENT_INDEXER_CATEGORIES": "1000",
            "TORRENT_INDEXER_TIMEOUT": "99",
        },
    )

    assert settings.url == "http://flag-indexer/api"
    assert settings.api_key == "flag-key"
    assert settings.categories == ("3000", "3040")
    assert settings.timeout == 12.0


def test_indexer_environment_is_used_when_flags_are_absent():
    args = cli._parser().parse_args([])
    settings = cli.indexer_settings(
        args,
        {
            "TORRENT_INDEXER_URL": "http://env-indexer/api",
            "TORRENT_INDEXER_API_KEY": "env-key",
            "TORRENT_INDEXER_CATEGORIES": "3000, 3010",
            "TORRENT_INDEXER_TIMEOUT": "8",
        },
    )

    assert settings.url == "http://env-indexer/api"
    assert settings.api_key == "env-key"
    assert settings.categories == ("3000", "3010")
    assert settings.timeout == 8.0


def test_client_flags_override_environment():
    args = cli._parser().parse_args(
        [
            "--qbittorrent-url",
            "http://flag-qbit:8080",
            "--qbittorrent-username",
            "flag-user",
            "--qbittorrent-password",
            "flag-pass",
            "--qbittorrent-category",
            "music",
            "--qbittorrent-save-path",
            "/flag/downloads",
        ]
    )
    settings = cli.client_settings(
        args,
        {
            "QBITTORRENT_URL": "http://env-qbit:8080",
            "QBITTORRENT_USERNAME": "env-user",
            "QBITTORRENT_PASSWORD": "env-pass",
            "QBITTORRENT_CATEGORY": "env",
            "QBITTORRENT_SAVE_PATH": "/env/downloads",
        },
    )

    assert settings.url == "http://flag-qbit:8080"
    assert settings.username == "flag-user"
    assert settings.password == "flag-pass"
    assert settings.category == "music"
    assert settings.save_path == "/flag/downloads"


def test_main_uses_flag_values_when_both_sources_are_set(
    tmp_path, monkeypatch
):
    configure_env(monkeypatch)
    client = FakeClient()
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    captured = wire(
        monkeypatch,
        platform=spotify_album_platform(1),
        indexer=indexer,
        client=client,
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--indexer-url",
            "http://flag-indexer/api",
            "--indexer-api-key",
            "flag-key",
            "--qbittorrent-url",
            "http://flag-qbit:8080",
            "--qbittorrent-username",
            "flag-user",
            "--qbittorrent-password",
            "flag-pass",
        ]
    )

    assert code == 0
    assert captured["indexer_settings"].url == "http://flag-indexer/api"
    assert captured["indexer_settings"].api_key == "flag-key"
    assert captured["client_settings"].url == "http://flag-qbit:8080"
    assert captured["client_settings"].username == "flag-user"


# ---------------------------------------------------------------------------
# Startup validation
# ---------------------------------------------------------------------------


def test_missing_indexer_config_exits_2_before_touching_metadata(
    tmp_path, monkeypatch, capsys
):
    configure_env(
        monkeypatch,
        TORRENT_INDEXER_URL=None,
        TORRENT_INDEXER_API_KEY=None,
    )
    monkeypatch.setattr(
        cli,
        "build_platforms",
        lambda: pytest.fail("metadata adapter must not be built"),
    )
    monkeypatch.setattr(
        cli, "collect", lambda *a, **k: pytest.fail("URL must not be fetched")
    )

    code = cli.main(
        [SPOTIFY_ALBUM, "--dir", str(tmp_path), "--db", str(tmp_path / "q.sqlite3")]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "TORRENT_INDEXER_URL" in captured.err
    assert "TORRENT_INDEXER_API_KEY" in captured.err
    assert "--indexer-url" in captured.err
    assert not (tmp_path / "q.sqlite3").exists()


def test_missing_indexer_key_names_the_variable(tmp_path, monkeypatch, capsys):
    configure_env(monkeypatch, TORRENT_INDEXER_API_KEY=None)

    code = cli.main([SPOTIFY_ALBUM, "--dir", str(tmp_path)])

    captured = capsys.readouterr()
    assert code == 2
    assert "TORRENT_INDEXER_API_KEY" in captured.err
    assert "--indexer-api-key" in captured.err


def test_missing_qbittorrent_config_exits_2(tmp_path, monkeypatch, capsys):
    configure_env(
        monkeypatch,
        QBITTORRENT_URL=None,
        QBITTORRENT_USERNAME=None,
        QBITTORRENT_PASSWORD=None,
    )
    indexer = FakeIndexer()
    wire(monkeypatch, platform=spotify_album_platform(), indexer=indexer)

    code = cli.main([SPOTIFY_ALBUM, "--dir", str(tmp_path)])

    captured = capsys.readouterr()
    assert code == 2
    assert "QBITTORRENT_URL" in captured.err
    assert "--qbittorrent-url" in captured.err
    assert indexer.caps_calls == 0


def test_qbittorrent_credentials_are_required_unless_an_api_key_is_set(
    tmp_path, monkeypatch, capsys
):
    configure_env(
        monkeypatch,
        QBITTORRENT_USERNAME=None,
        QBITTORRENT_PASSWORD=None,
    )
    wire(monkeypatch, platform=spotify_album_platform(), indexer=FakeIndexer())

    code = cli.main([SPOTIFY_ALBUM, "--dir", str(tmp_path)])

    captured = capsys.readouterr()
    assert code == 2
    assert "QBITTORRENT_USERNAME" in captured.err
    assert "QBITTORRENT_PASSWORD" in captured.err
    assert "QBITTORRENT_API_KEY" in captured.err


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--file-template", "../{title}"),
        ("--file-template", "{bogus}"),
        ("--dir-template", "../escape"),
        ("--dir-template", "/absolute"),
        ("--dir-template", "{bogus}"),
    ],
)
def test_invalid_naming_template_fails_before_any_network_work(
    tmp_path, monkeypatch, capsys, flag, value
):
    configure_env(monkeypatch)
    monkeypatch.setattr(
        cli, "build_indexer", lambda settings: pytest.fail("indexer built")
    )
    monkeypatch.setattr(
        cli, "build_platforms", lambda: pytest.fail("metadata adapters built")
    )
    monkeypatch.setattr(
        cli, "collect", lambda *a, **k: pytest.fail("URL fetched")
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--dry-run",
            flag,
            value,
        ]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "error:" in captured.err
    assert not (tmp_path / ".queue.sqlite3").exists()


def test_dry_run_does_not_require_qbittorrent(tmp_path, monkeypatch, capsys):
    configure_env(
        monkeypatch,
        QBITTORRENT_URL=None,
        QBITTORRENT_USERNAME=None,
        QBITTORRENT_PASSWORD=None,
    )
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(monkeypatch, platform=spotify_album_platform(1), indexer=indexer)
    monkeypatch.setattr(
        cli, "build_client", lambda settings: pytest.fail("no qBittorrent")
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--dry-run",
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "selected:" in captured.err
    assert "qBittorrent" not in captured.err


def test_a_failed_indexer_capabilities_check_is_a_clear_config_error(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    indexer = FakeIndexer(
        caps_error=IndexerError("indexer error: check TORRENT_INDEXER_API_KEY")
    )
    wire(monkeypatch, platform=spotify_album_platform(), indexer=indexer)

    code = cli.main([SPOTIFY_ALBUM, "--dir", str(tmp_path), "--dry-run"])

    captured = capsys.readouterr()
    assert code == 2
    assert "cannot use the torrent indexer" in captured.err
    assert "TORRENT_INDEXER_API_KEY" in captured.err


# ---------------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------------


def test_dry_run_selects_a_release_and_prints_every_rejection(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    indexer = FakeIndexer(
        [
            release("Artist - Album (2020) [FLAC 16/44.1]", seeders=10),
            release("Artist - Album (2020) [FLAC 24/96]", seeders=10),
            release("Artist - Album (2020) [MP3 320]", seeders=10),
            release("Artist - Album (2020) [FLAC 16/44.1]", seeders=0,
                    info_hash="b" * 40),
        ]
    )
    wire(monkeypatch, platform=spotify_album_platform(2), indexer=indexer)
    monkeypatch.setattr(
        cli, "build_client", lambda settings: pytest.fail("no qBittorrent")
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--dry-run",
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "searching: Artist - Album" in captured.err
    assert "selected:" in captured.err
    assert "FLAC 16/44.1" in captured.err
    assert "from FakeIndexer" in captured.err
    assert "only above quality ceiling (needs --allow-better)" in captured.err
    assert "only lossy (needs --allow-lossy)" in captured.err
    assert "no seeders" in captured.err
    # The dry run must not create a queue or write media.
    assert not (tmp_path / "q.sqlite3").exists()
    assert list(tmp_path.iterdir()) == []
    assert indexer.calls  # it did search


def test_dry_run_allow_better_permits_the_higher_tier(monkeypatch, tmp_path, capsys):
    configure_env(monkeypatch)
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 24/96]")])
    wire(monkeypatch, platform=spotify_album_platform(1), indexer=indexer)

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--dry-run",
            "--quality",
            "cd",
            "--allow-better",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "selected:" in captured.err
    assert "FLAC 24/96" in captured.err
    assert "quality ceiling" not in captured.err


def test_dry_run_allow_lossy_permits_mp3(monkeypatch, tmp_path, capsys):
    configure_env(monkeypatch)
    indexer = FakeIndexer([release("Artist - Album (2020) [MP3 320]")])
    wire(monkeypatch, platform=spotify_album_platform(1), indexer=indexer)

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--dry-run",
            "--allow-lossy",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "selected:" in captured.err
    assert "MP3" in captured.err
    assert "needs --allow-lossy" not in captured.err


def test_dry_run_reports_no_release_with_the_taxonomy_reason(
    monkeypatch, tmp_path, capsys
):
    configure_env(monkeypatch)
    wire(
        monkeypatch,
        platform=spotify_album_platform(1),
        indexer=FakeIndexer([]),
    )

    code = cli.main(
        [SPOTIFY_ALBUM, "--dir", str(tmp_path), "--dry-run"]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "unmatched: Artist - Track 1 (no release found)" in captured.err


def test_dry_run_offset_limit_reports_deferred(monkeypatch, tmp_path, capsys):
    configure_env(monkeypatch)
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(monkeypatch, platform=spotify_album_platform(3), indexer=indexer)

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--dry-run",
            "--limit",
            "1",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "2 deferred" in captured.out
    assert "deferred: 2 track(s) left pending" in captured.out


# ---------------------------------------------------------------------------
# Normal runs
# ---------------------------------------------------------------------------


def test_normal_run_downloads_imports_and_removes_the_torrent(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    client = FakeClient()
    importer = FakeImporter()
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(
        monkeypatch,
        platform=spotify_album_platform(2),
        indexer=indexer,
        client=client,
        importer=importer,
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert client.version_calls == 1
    assert len(client.added) == 1
    info_hash = client.added[0][0].info_hash
    assert client.removed == [(info_hash, True)]
    assert "selected:" in captured.err
    assert "downloading: 42% (1.2 MB/s)" in captured.err
    assert "done: Artist - Track 1 (16/44.1, from FakeIndexer)" in captured.out
    assert "torrents: removed with their data after import" in captured.err
    assert "summary: 2 done, 0 unmatched, 0 failed" in captured.out

    rows = wanted_rows(tmp_path / "q.sqlite3")
    assert len(rows) == 2
    assert set(rows.values()) == {"complete"}


def test_single_track_satisfied_by_an_album_pack_reports_the_fallback(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    indexer = FakeIndexer(
        [release("Artist - Album (2020) [FLAC 16/44.1] 12 tracks")]
    )
    wire(
        monkeypatch,
        platform=spotify_track_platform(),
        indexer=indexer,
        client=FakeClient(),
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_TRACK,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert (
        "done: Artist - Single (16/44.1, from FakeIndexer,"
        " album pack for a single track)"
    ) in captured.out


def test_album_pack_with_unknown_track_count_still_reports_the_fallback(
    tmp_path, monkeypatch, capsys
):
    # The indexer may not state a track count before download, so the release
    # cannot declare itself a pack.  It is still an album pack: the matcher
    # reached it through the album title, not the wanted track title.
    configure_env(monkeypatch)
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(
        monkeypatch,
        platform=spotify_track_platform(),
        indexer=indexer,
        client=FakeClient(),
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_TRACK,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "album pack for a single track" in captured.out


def test_single_track_release_is_not_reported_as_an_album_pack(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    indexer = FakeIndexer(
        [release("Artist - Single (2020) [FLAC 16/44.1] 1 track")]
    )
    wire(
        monkeypatch,
        platform=spotify_track_platform(),
        indexer=indexer,
        client=FakeClient(),
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_TRACK,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "done: Artist - Single (16/44.1, from FakeIndexer)" in captured.out
    assert "album pack for a single track" not in captured.out


def test_album_acquisition_is_not_reported_as_a_single_track_fallback(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    indexer = FakeIndexer(
        [release("Artist - Album (2020) [FLAC 16/44.1] 12 tracks")]
    )
    wire(
        monkeypatch,
        platform=spotify_album_platform(2),
        indexer=indexer,
        client=FakeClient(),
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "album pack for a single track" not in captured.out


def test_keep_torrents_leaves_the_torrent_seeding(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    client = FakeClient()
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(
        monkeypatch,
        platform=spotify_album_platform(1),
        indexer=indexer,
        client=client,
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--keep-torrents",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert client.removed == []
    assert "torrents: kept seeding after import (--keep-torrents)" in captured.err


def test_quality_ceiling_is_reported_on_the_done_line(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    client = FakeClient()
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 24/96]")])
    wire(
        monkeypatch,
        platform=spotify_album_platform(1),
        indexer=indexer,
        client=client,
        importer=FakeImporter(Quality.HIRES_96),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
            "--allow-better",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "24/96" in captured.out
    assert "above requested cd (--allow-better)" in captured.out


def test_unmatched_acquisition_reports_no_release_and_exits_1(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    client = FakeClient()
    wire(
        monkeypatch,
        platform=spotify_album_platform(2),
        indexer=FakeIndexer([]),
        client=client,
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "unmatched: Artist - Track 1 (no release found)" in captured.err
    assert "summary: 0 done, 2 unmatched, 0 failed" in captured.out
    assert client.added == []
    rows = wanted_rows(tmp_path / "q.sqlite3")
    assert set(rows.values()) == {"unmatched"}


def test_limit_leaves_the_rest_pending_and_a_rerun_finishes_them(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    client = FakeClient()
    importer = FakeImporter()
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(
        monkeypatch,
        platform=spotify_album_platform(3),
        indexer=indexer,
        client=client,
        importer=importer,
    )
    db = tmp_path / "q.sqlite3"

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(db),
            "--limit",
            "2",
            "--quality",
            "cd",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "2 done" in captured.out
    assert "1 deferred" in captured.out
    rows = wanted_rows(db)
    assert sorted(rows.values()) == ["complete", "complete", "pending"]

    # A no-URL resume drains the remaining pending row.
    code = cli.main(["--dir", str(tmp_path), "--db", str(db), "--quality", "cd"])

    captured = capsys.readouterr()
    assert code == 0
    assert "1 done" in captured.out
    assert set(wanted_rows(db).values()) == {"complete"}


def test_resume_reenriches_incomplete_queue_rows_and_persists_them(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    db = tmp_path / "q.sqlite3"
    incomplete_track = Track(
        id="t1",
        title="In the End",
        artist="Linkin Park",
        duration_seconds=216,
        platform="spotify",
        native_id="t1",
    )
    complete_track = Track(
        id="t2",
        title="Numb",
        artist="Linkin Park",
        album="Meteora",
        track_number=1,
        duration_seconds=185,
        platform="spotify",
        native_id="t2",
        year=2003,
        disc_number=1,
        cover_url="https://cdn.example/meteora.jpg",
    )
    queue = SqliteQueue(db)
    incomplete = WantedOccurrence.direct(incomplete_track)
    complete = WantedOccurrence.direct(complete_track)
    queue.add_occurrences([incomplete, complete])
    queue.close()

    payloads = {
        "/search": {
            "data": [
                {
                    "title": "In the End",
                    "duration": 216,
                    "artist": {"name": "Linkin Park"},
                    "album": {
                        "id": 99,
                        "title": "Hybrid Theory",
                        "release_date": None,
                    },
                }
            ]
        },
        "/album/99": {
            "id": 99,
            "title": "Hybrid Theory",
            "release_date": "2000-10-24",
            "cover_xl": "https://cdn.example/hybrid-xl.jpg",
        },
        "/album/99/tracks": {
            "data": [
                {
                    "title": "In the End",
                    "duration": 216,
                    "artist": {"name": "Linkin Park"},
                    "track_position": 8,
                    "disk_number": 1,
                }
            ]
        },
    }
    calls = []

    def handler(request):
        calls.append(request.url)
        return httpx.Response(200, json=payloads[request.url.path])

    deezer_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        cli,
        "enrich_occurrences",
        lambda occurrences: deezer_enrich_occurrences(
            occurrences, client=deezer_client
        ),
    )
    wire(
        monkeypatch,
        platform=FakePlatform("spotify"),
        indexer=FakeIndexer(),
        client=FakeClient(),
    )

    code = cli.main(
        [
            "--dir",
            str(tmp_path),
            "--db",
            str(db),
            "--quality",
            "cd",
            "--limit",
            "0",
        ]
    )

    assert code == 0
    assert [url.path for url in calls] == [
        "/search",
        "/album/99",
        "/album/99/tracks",
    ]
    reopened = SqliteQueue(db)
    try:
        enriched = reopened.occurrence(incomplete.key).track
        untouched = reopened.occurrence(complete.key).track
    finally:
        reopened.close()
    assert enriched.album == "Hybrid Theory"
    assert enriched.year == 2000
    assert enriched.track_number == 8
    assert enriched.disc_number == 1
    assert enriched.cover_url == "https://cdn.example/hybrid-xl.jpg"
    assert untouched == complete_track


def test_resume_does_not_re_enrich_completed_rows(tmp_path, monkeypatch):
    configure_env(monkeypatch)
    db = tmp_path / "q.sqlite3"
    complete_track = Track(
        id="t1",
        title="In the End",
        artist="Linkin Park",
        duration_seconds=216,
        platform="spotify",
        native_id="t1",
    )
    pending_track = Track(
        id="t2",
        title="Numb",
        artist="Linkin Park",
        duration_seconds=185,
        platform="spotify",
        native_id="t2",
    )
    queue = SqliteQueue(db)
    complete = WantedOccurrence.direct(complete_track)
    pending = WantedOccurrence.direct(pending_track)
    queue.add_occurrences([complete, pending])
    queue.complete_occurrence(complete.key, "/music/in-the-end.flac")
    queue.close()

    seen: list[list[str]] = []

    def fake_enrich(occurrences):
        occurrences = list(occurrences)
        seen.append([occurrence.key for occurrence in occurrences])
        return occurrences

    monkeypatch.setattr(cli, "enrich_occurrences", fake_enrich)
    wire(
        monkeypatch,
        platform=FakePlatform("spotify"),
        indexer=FakeIndexer(),
        client=FakeClient(),
    )

    code = cli.main(
        [
            "--dir",
            str(tmp_path),
            "--db",
            str(db),
            "--quality",
            "cd",
            "--limit",
            "0",
        ]
    )

    assert code == 0
    assert seen == [[pending.key]]
    reopened = SqliteQueue(db)
    try:
        untouched = reopened.occurrence(complete.key)
    finally:
        reopened.close()
    assert untouched.track == complete_track
    assert untouched.status.value == "complete"


def test_retry_failed_flag_requeues_and_clears_exhausted_candidates(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    db = tmp_path / "q.sqlite3"
    queue = SqliteQueue(db)
    occurrence = WantedOccurrence.direct(track("t1", title="Song"))
    queue.add_occurrences([occurrence])
    dead = release("Artist - Song (2020) [FLAC 16/44.1]")
    queue.set_occurrence_status(
        occurrence.key, State.FAILED, reason="download failed"
    )
    queue.set_acquisition_state(
        occurrence.acquisition_id, State.FAILED, reason="download failed"
    )
    queue.select_release(occurrence.acquisition_id, dead)
    queue.add_candidate(
        Candidate(
            acquisition_id=occurrence.acquisition_id,
            release=dead,
            reason="download failed",
            attempts=2,
        )
    )
    queue.close()
    wire(
        monkeypatch,
        platform=FakePlatform("spotify"),
        indexer=FakeIndexer(),
        client=FakeClient(),
    )

    code = cli.main(
        [
            "--dir",
            str(tmp_path),
            "--db",
            str(db),
            "--quality",
            "cd",
            "--limit",
            "0",
            "--retry-failed",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "retry: re-queued 1 track(s)" in captured.out
    reopened = SqliteQueue(db)
    try:
        row = reopened.occurrence(occurrence.key)
        acquisition = reopened.acquisition(occurrence.acquisition_id)
        assert row.status is State.PENDING and row.reason is None
        assert acquisition.state is State.PENDING
        assert acquisition.reason is None
        assert acquisition.selected is None
        assert reopened.candidates(occurrence.acquisition_id) == []
    finally:
        reopened.close()


def test_resubmitting_url_clears_exhausted_candidates(
    tmp_path, monkeypatch
):
    configure_env(monkeypatch)
    db = tmp_path / "q.sqlite3"
    native = "4uLU6hMCjMI75M1A2tKUQC"
    queue = SqliteQueue(db)
    occurrence = WantedOccurrence.direct(track(native, title="Single"))
    queue.add_occurrences([occurrence])
    dead = release("Artist - Single (2020) [FLAC 16/44.1]")
    queue.set_occurrence_status(
        occurrence.key, State.FAILED, reason="download failed"
    )
    queue.set_acquisition_state(
        occurrence.acquisition_id, State.FAILED, reason="download failed"
    )
    queue.select_release(occurrence.acquisition_id, dead)
    queue.add_candidate(
        Candidate(
            acquisition_id=occurrence.acquisition_id,
            release=dead,
            reason="download failed",
            attempts=2,
        )
    )
    queue.close()
    wire(
        monkeypatch,
        platform=spotify_track_platform(),
        indexer=FakeIndexer(),
        client=FakeClient(),
    )

    code = cli.main(
        [
            SPOTIFY_TRACK,
            "--dir",
            str(tmp_path),
            "--db",
            str(db),
            "--quality",
            "cd",
            "--limit",
            "0",
        ]
    )

    assert code == 0
    reopened = SqliteQueue(db)
    try:
        row = reopened.occurrence(occurrence.key)
        assert row.status is State.PENDING and row.reason is None
        assert reopened.candidates(occurrence.acquisition_id) == []
    finally:
        reopened.close()


def test_metadata_failure_is_visible_and_not_a_crash(
    tmp_path, monkeypatch, capsys
):
    configure_env(monkeypatch)
    platform = FakePlatform(
        "spotify",
        albums={},
        errors={("album", "1ATL5GLyefJaxhQzSPVrLX"): RuntimeError("gone")},
    )
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(
        monkeypatch,
        platform=platform,
        indexer=indexer,
        client=FakeClient(),
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "unmatched:" in captured.err
    assert "(metadata error: gone)" in captured.err
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# Verbose output / secret hygiene
# ---------------------------------------------------------------------------


def test_verbose_rejections_redact_the_indexer_key(
    tmp_path, monkeypatch, capsys
):
    secret = "super-secret-indexer-key"
    configure_env(monkeypatch, TORRENT_INDEXER_API_KEY=secret)
    client = FakeClient()
    indexer = FakeIndexer(
        [release(f"Artist - Album (2020) [MP3 320] {secret}")]
    )
    wire(
        monkeypatch,
        platform=spotify_album_platform(1),
        indexer=indexer,
        client=client,
        importer=FakeImporter(),
    )

    code = cli.main(
        [
            SPOTIFY_ALBUM,
            "--dir",
            str(tmp_path),
            "--db",
            str(tmp_path / "q.sqlite3"),
            "--quality",
            "cd",
            "--verbose",
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "rejected:" in captured.err
    assert "only lossy (needs --allow-lossy)" in captured.err
    assert secret not in captured.out
    assert secret not in captured.err


def test_startup_error_redacts_the_indexer_key(tmp_path, monkeypatch, capsys):
    secret = "super-secret-indexer-key"
    configure_env(monkeypatch, TORRENT_INDEXER_API_KEY=secret)
    indexer = FakeIndexer(
        caps_error=IndexerError(f"indexer error: rejected {secret}")
    )
    wire(monkeypatch, platform=spotify_album_platform(), indexer=indexer)

    code = cli.main([SPOTIFY_ALBUM, "--dir", str(tmp_path), "--dry-run"])

    captured = capsys.readouterr()
    assert code == 2
    assert secret not in captured.out
    assert secret not in captured.err
    assert "[redacted]" in captured.err


# ---------------------------------------------------------------------------
# Provenance and the removed streaming surface
# ---------------------------------------------------------------------------


def test_occurrences_preserve_direct_album_playlist_and_artist_provenance():
    direct = Track(
        id="t1",
        title="Single",
        artist="Artist",
        platform="spotify",
        native_id="t1",
    )
    direct_item = IntakeItem(
        url=SPOTIFY_TRACK,
        platform="spotify",
        kind="track",
        native_id="t1",
        metadata=direct,
        tracks=[direct],
    )
    [direct_occurrence] = cli.occurrences_for(direct_item)
    assert direct_occurrence.kind is OccurrenceKind.TRACK
    assert direct_occurrence.key == "track:spotify:t1"

    album_track = track("t2", title="Two", number=2)
    album = Album(
        id="a1",
        title="Album",
        artist="Artist",
        platform="spotify",
        native_id="a1",
    )
    album_item = IntakeItem(
        url=SPOTIFY_ALBUM,
        platform="spotify",
        kind="album",
        native_id="a1",
        metadata=album,
        tracks=[album_track],
    )
    [album_occurrence] = cli.occurrences_for(album_item)
    assert album_occurrence.kind is OccurrenceKind.ALBUM_TRACK
    assert album_occurrence.key == "album:spotify:a1:1:2"
    assert album_occurrence.position == 2

    playlist = Playlist(id="p1", title="Mix", platform="spotify", native_id="p1")
    duplicate = track("t3", title="Again", number=7)
    playlist_item = IntakeItem(
        url=SPOTIFY_PLAYLIST,
        platform="spotify",
        kind="playlist",
        native_id="p1",
        metadata=playlist,
        tracks=[duplicate, duplicate],
    )
    first, second = cli.occurrences_for(playlist_item)
    assert first.kind is OccurrenceKind.PLAYLIST_ENTRY
    assert first.key != second.key
    assert (first.position, second.position) == (1, 2)
    assert (first.track.track_total, second.track.track_total) == (2, 2)


def test_artist_expansion_uses_each_album_identity():
    album = Album(
        id="a9",
        title="Later",
        artist="Artist",
        platform="spotify",
        native_id="a9",
    )
    artist_item = IntakeItem(
        url=SPOTIFY_ARTIST,
        platform="spotify",
        kind="artist",
        native_id="ar1",
        metadata=Album(id="art", title="Artist", artist="Artist"),
        albums=[
            AlbumTracks(
                album=album,
                tracks=[track("t9", title="Nine", album="Later", number=1)],
            )
        ],
    )

    [occurrence] = cli.occurrences_for(artist_item)
    assert occurrence.kind is OccurrenceKind.ALBUM_TRACK
    assert occurrence.key == "album:spotify:a9:1:1"


def test_no_qobuz_or_streaming_environment_variable_is_read(
    tmp_path, monkeypatch, capsys
):
    class RecordingEnv(dict):
        def __init__(self, values):
            super().__init__(values)
            self.read: set[str] = set()

        def get(self, key, default=None):
            self.read.add(key)
            return super().get(key, default)

    values = {
        "TORRENT_INDEXER_URL": "http://indexer.local/api",
        "TORRENT_INDEXER_API_KEY": "indexer-key",
        "QOBUZ_USER_AUTH_TOKEN": "qobuz-token-sentinel",
        "QOBUZ_APP_ID": "qobuz-app-sentinel",
        "QOBUZ_APP_SECRET": "qobuz-secret-sentinel",
        "QOBUZ_EMAIL": "qobuz-email-sentinel",
        "QOBUZ_PASSWORD": "qobuz-password-sentinel",
        "DEEZER_ARL": "deezer-arl-sentinel",
    }
    env = RecordingEnv(values)
    monkeypatch.setattr(cli.os, "environ", env)
    indexer = FakeIndexer([release("Artist - Album (2020) [FLAC 16/44.1]")])
    wire(monkeypatch, platform=spotify_album_platform(1), indexer=indexer)

    code = cli.main([SPOTIFY_ALBUM, "--dir", str(tmp_path), "--dry-run"])

    captured = capsys.readouterr()
    assert code == 0
    assert not any(
        name.startswith(("QOBUZ", "DEEZER", "TIDAL")) for name in env.read
    )
    for sentinel in (
        "qobuz-token-sentinel",
        "qobuz-secret-sentinel",
        "qobuz-password-sentinel",
        "deezer-arl-sentinel",
    ):
        assert sentinel not in captured.out
        assert sentinel not in captured.err


def test_help_describes_torrents_not_subscriptions(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--help"])

    assert exit_info.value.code == 0
    text = capsys.readouterr().out.lower()
    assert "torrent" in text
    assert "metadata only" in text
    assert "qobuz subscription" not in text
    assert "--source" not in text
    assert "--tidal" not in text


# ---------------------------------------------------------------------------
# qBittorrent timeouts and doctor
# ---------------------------------------------------------------------------


def test_qbittorrent_timeouts_default_flags_and_environment():
    defaults = cli.client_settings(cli._parser().parse_args([]), {})
    assert defaults.stall_timeout == cli.DEFAULT_STALL_TIMEOUT
    assert defaults.completion_timeout == cli.DEFAULT_COMPLETION_TIMEOUT

    env = {
        "QBITTORRENT_STALL_TIMEOUT": "45",
        "QBITTORRENT_COMPLETION_TIMEOUT": "7200",
    }
    from_env = cli.client_settings(cli._parser().parse_args([]), env)
    assert from_env.stall_timeout == 45
    assert from_env.completion_timeout == 7200

    flags = cli._parser().parse_args(
        [
            "--qbittorrent-stall-timeout",
            "0",
            "--qbittorrent-completion-timeout",
            "5400",
        ]
    )
    from_flags = cli.client_settings(flags, env)
    assert from_flags.stall_timeout == 0
    assert from_flags.completion_timeout == 5400


def test_qbittorrent_timeout_validation():
    args = cli._parser().parse_args([])

    with pytest.raises(ValueError, match="must be a number"):
        cli.client_settings(args, {"QBITTORRENT_STALL_TIMEOUT": "soon"})
    with pytest.raises(ValueError, match="non-negative"):
        cli.client_settings(args, {"QBITTORRENT_STALL_TIMEOUT": "-1"})
    with pytest.raises(ValueError, match="positive"):
        cli.client_settings(args, {"QBITTORRENT_COMPLETION_TIMEOUT": "0"})


def test_build_client_passes_the_timeouts():
    settings = cli.ClientSettings(
        url="http://qbit:8080",
        username="admin",
        password="secret",
        api_key=None,
        category=None,
        save_path=None,
        stall_timeout=0,
        completion_timeout=7200,
    )
    client = cli.build_client(settings)
    try:
        assert client._config.stall_timeout is None
        assert client._config.completion_timeout == 7200
    finally:
        client.close()


class DoctorClient:
    def __init__(self, preferences, transfer=None):
        self._preferences = preferences
        self._transfer = transfer or {"connection_status": "connected"}
        self.closed = False

    def version(self):
        return "v5.0.0"

    def preferences(self):
        return self._preferences

    def transfer_info(self):
        return self._transfer

    def close(self):
        self.closed = True


def test_doctor_reports_a_throttled_qbittorrent_without_an_indexer(
    monkeypatch, capsys
):
    configure_env(
        monkeypatch,
        TORRENT_INDEXER_URL=None,
        TORRENT_INDEXER_API_KEY=None,
    )
    monkeypatch.setattr(
        cli, "build_platforms", lambda: pytest.fail("metadata must not be built")
    )
    client = DoctorClient(
        {
            "dl_limit": 2 * 1024 * 1024,
            "scheduler_enabled": False,
            "max_active_downloads": 2,
            "queueing_enabled": True,
            "dht": True,
            "pex": True,
            "lsd": True,
            "listen_port": 6881,
        },
    )
    monkeypatch.setattr(cli, "build_client", lambda settings: client)

    code = cli.main(["--doctor", "--max-parallel", "6"])

    captured = capsys.readouterr()
    assert code == 1
    assert client.closed
    assert "qBittorrent v5.0.0" in captured.out
    assert "WARN  global download limit" in captured.out
    assert "WARN  active downloads" in captured.out
    assert "summary:" in captured.out
    assert captured.err == ""


def test_doctor_exits_zero_when_nothing_is_throttled(monkeypatch, capsys):
    configure_env(monkeypatch)
    client = DoctorClient(
        {
            "dl_limit": 0,
            "scheduler_enabled": False,
            "max_active_downloads": 5,
            "queueing_enabled": True,
            "dht": True,
            "pex": True,
            "lsd": True,
            "listen_port": 6881,
        }
    )
    monkeypatch.setattr(cli, "build_client", lambda settings: client)

    code = cli.main(["--doctor"])

    captured = capsys.readouterr()
    assert code == 0
    assert "0 warning(s)" in captured.out


def test_doctor_without_qbittorrent_config_exits_2(monkeypatch, capsys):
    configure_env(
        monkeypatch,
        QBITTORRENT_URL=None,
        QBITTORRENT_USERNAME=None,
        QBITTORRENT_PASSWORD=None,
    )
    monkeypatch.setattr(
        cli, "build_client", lambda settings: pytest.fail("no client")
    )

    code = cli.main(["--doctor"])

    captured = capsys.readouterr()
    assert code == 2
    assert "QBITTORRENT_URL" in captured.err


def test_cli_annotations_resolve_at_runtime():
    import typing

    from jukebox import cli

    hints = typing.get_type_hints(cli._uses_album_pack_for_one_track)
    assert "acquisition" in hints
    assert "release" in hints
