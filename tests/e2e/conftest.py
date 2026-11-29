"""Fixtures for the offline end-to-end harness.

The only sockets any scenario may open are the two loopback fakes created
here.  The autouse guard also refuses DNS lookups and connects to anything
else, so a real indexer, qBittorrent or metadata API cannot be reached even by
accident.
"""

from __future__ import annotations

import io
import logging
import socket
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from support import (  # noqa: E402
    API_KEY,
    QBIT_PASSWORD,
    QBIT_USERNAME,
    FakeLyrics,
    FakeQBittorrentServer,
    FakeTorznabServer,
    NullSource,
    load_platforms,
    metadata_tracks,
)

from qobuz_downloader import cli  # noqa: E402
from qobuz_downloader.queue import SqliteQueue  # noqa: E402
from qobuz_downloader.torrent import (  # noqa: E402
    LibraryImporter,
    LiveTorznab,
    QBittorrentClient,
    QBittorrentConfig,
)


@dataclass(frozen=True, slots=True)
class RunResult:
    code: int
    stdout: str
    stderr: str


class Harness:
    """Drive the real CLI against the fake servers and fixture metadata."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        torznab: FakeTorznabServer,
        qbittorrent: FakeQBittorrentServer,
        fixtures_dir: Path,
    ) -> None:
        self.tmp_path = tmp_path
        self.torznab = torznab
        self.qbittorrent = qbittorrent
        self.fixtures_dir = fixtures_dir
        self.library = tmp_path / "library"
        self.library.mkdir(parents=True, exist_ok=True)
        self.downloads = qbittorrent.download_root
        self.db_path = tmp_path / "queue.sqlite3"
        self.poll_interval = 0.01
        self.completion_timeout = 2.0
        self.platforms = load_platforms(fixtures_dir / "metadata")
        self.tracks = metadata_tracks(self.platforms)
        self._install(monkeypatch)

    # -- wiring ----------------------------------------------------------
    def _install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key, value in {
            "TORRENT_INDEXER_URL": self.torznab.api_url,
            "TORRENT_INDEXER_API_KEY": API_KEY,
            "TORRENT_INDEXER_TIMEOUT": "5",
            "QBITTORRENT_URL": self.qbittorrent.url,
            "QBITTORRENT_USERNAME": QBIT_USERNAME,
            "QBITTORRENT_PASSWORD": QBIT_PASSWORD,
            "QBITTORRENT_SAVE_PATH": str(self.downloads),
        }.items():
            monkeypatch.setenv(key, value)
        for key in (
            "TORRENT_INDEXER_CATEGORIES",
            "QBITTORRENT_API_KEY",
            "QBITTORRENT_CATEGORY",
            "SPOTIFY_CLIENT_ID",
            "SPOTIFY_CLIENT_SECRET",
        ):
            monkeypatch.delenv(key, raising=False)

        def build_indexer(settings: Any) -> LiveTorznab:
            assert settings.url == self.torznab.api_url
            assert settings.api_key == API_KEY
            return LiveTorznab(
                settings.url,
                settings.api_key,
                categories=settings.categories,
                timeout=5.0,
                # No retry backoff: an indexer error scenario must stay fast.
                retries=0,
            )

        def build_client(settings: Any) -> QBittorrentClient:
            assert settings.url == self.qbittorrent.url
            assert settings.username == QBIT_USERNAME
            assert settings.password == QBIT_PASSWORD
            return QBittorrentClient(
                QBittorrentConfig(
                    url=settings.url,
                    username=settings.username,
                    password=settings.password,
                    save_path=settings.save_path,
                    timeout=5.0,
                    poll_interval=self.poll_interval,
                    completion_timeout=self.completion_timeout,
                )
            )

        def build_platforms(environ: Any = None) -> dict[str, Any]:
            return self.platforms

        def build_importer(args: Any, naming: Any) -> LibraryImporter:
            lyrics = None if args.no_lyrics else FakeLyrics()
            return LibraryImporter(
                naming, lyrics=lyrics, source=NullSource()
            )

        monkeypatch.setattr(cli, "build_indexer", build_indexer)
        monkeypatch.setattr(cli, "build_client", build_client)
        monkeypatch.setattr(cli, "build_platforms", build_platforms)
        monkeypatch.setattr(cli, "build_importer", build_importer)

    # -- invocation ------------------------------------------------------
    def run(self, *urls: str, args: list[str] | tuple[str, ...] = ()) -> RunResult:
        argv = [str(url) for url in urls]
        argv.extend(
            [
                "--dir",
                str(self.library),
                "--db",
                str(self.db_path),
                *args,
            ]
        )
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return RunResult(code=code, stdout=out.getvalue(), stderr=err.getvalue())

    # -- assertions helpers ---------------------------------------------
    def serve(self, query: str, fixture: str) -> None:
        self.torznab.serve_file(
            query, self.fixtures_dir / "torznab" / fixture
        )

    def register(self, info_hash: str, fixture: Any) -> None:
        self.qbittorrent.register(info_hash, fixture)

    def snapshot(self) -> tuple[list[Any], list[Any]]:
        queue = SqliteQueue(self.db_path)
        try:
            return queue.occurrences(), queue.torrents()
        finally:
            queue.close()

    @property
    def added_hashes(self) -> list[str]:
        return [
            request["info_hash"] for request in self.qbittorrent.add_requests
        ]

    @property
    def deleted_hashes(self) -> list[str]:
        return [
            request["hashes"] for request in self.qbittorrent.delete_requests
        ]

    def fake_hosts(self) -> set[str]:
        return self.torznab.hosts | self.qbittorrent.hosts

    def expected_fake_hosts(self) -> set[str]:
        return {
            f"127.0.0.1:{self.torznab.httpd.server_port}",
            f"127.0.0.1:{self.qbittorrent.httpd.server_port}",
        }

    def audio_files(self) -> list[Path]:
        return sorted(
            path
            for path in self.library.rglob("*")
            if path.is_file() and path.suffix in {".flac", ".mp3"}
        )


@pytest.fixture(autouse=True)
def restore_logging():
    """The CLI configures global log levels; do not leak them to other tests."""

    names = (
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore.socks",
    )
    saved = {name: logging.getLogger(name).level for name in names}
    root = logging.getLogger()
    root_level = root.level
    try:
        yield
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)
        root.setLevel(root_level)


@pytest.fixture(autouse=True)
def offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse every non-loopback socket operation for the whole e2e suite."""

    allowed = {"127.0.0.1", "::1", "localhost", ""}
    real_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host: str, *args: Any, **kwargs: Any):
        if host not in allowed:
            raise AssertionError(
                f"e2e harness attempted external DNS resolution: {host!r}"
            )
        return real_getaddrinfo(host, *args, **kwargs)

    real_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else ""
        if host not in allowed:
            raise AssertionError(
                f"e2e harness attempted external connection: {address!r}"
            )
        return real_connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return HERE / "fixtures"


@pytest.fixture
def torznab() -> FakeTorznabServer:
    server = FakeTorznabServer()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def qbittorrent(tmp_path: Path) -> FakeQBittorrentServer:
    server = FakeQBittorrentServer(tmp_path / "downloads")
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    torznab: FakeTorznabServer,
    qbittorrent: FakeQBittorrentServer,
    fixtures_dir: Path,
) -> Harness:
    return Harness(tmp_path, monkeypatch, torznab, qbittorrent, fixtures_dir)
