"""Helpers for the offline end-to-end harness.

Nothing in this module talks to a real service.  The two HTTP fakes listen on
loopback and implement only the endpoint shapes the production clients use;
metadata is loaded from the small JSON fixtures beside this file, and every
audio byte is generated at test time.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from qobuz_downloader.domain import Album, Artist, Playlist, Track
from qobuz_downloader.engine import _tags
from qobuz_downloader.engine._source import ByteResponse, ByteSource
from qobuz_downloader.intake import FakePlatform
from qobuz_downloader.lyrics import LyricsSource
from qobuz_downloader.torrent import (
    info_hash_from_magnet,
    info_hash_from_torrent,
)

API_KEY = "e2e-torznab-key"
QBIT_USERNAME = "e2e"
QBIT_PASSWORD = "e2e-password"
INDEXER_NAME = "Fake Indexer"

SPOTIFY_PLAYLIST_URL = (
    "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
)
QOBUZ_ALBUM_URL = (
    "https://www.qobuz.com/album/night-drive/0060254746222"
)
DEEZER_ARTIST_URL = "https://www.deezer.com/artist/900001"
TIDAL_TRACK_URL = "https://tidal.com/track/501"

SINGLE_HASH = "a1" * 20
ALBUM_HASH = "b2" * 20
FIRST_LIGHT_HASH = "c3" * 20
SECOND_WAVE_HASH = "d4" * 20
CD_HASH = "e5" * 20
HIRES_HASH = "f6" * 20
LOSSY_HASH = "07" * 20
DEAD_HASH = "18" * 20
PARTIAL_HASH = "29" * 20
COMPLETE_HASH = "3a" * 20
ZIP_HASH = "4b" * 20
RAR_HASH = "5c" * 20


# ---------------------------------------------------------------------------
# Generated audio
# ---------------------------------------------------------------------------


def flac_bytes(
    *, size: int = 4096, sample_rate: int = 44_100, bit_depth: int = 16
) -> bytes:
    header = b"fLaC" + bytes([0x80, 0x00, 0x00, 0x22])
    streaminfo = struct.pack(">HH", 4096, 4096) + b"\x00" * 6
    packed = (
        (sample_rate << 44)
        | (1 << 41)
        | ((bit_depth - 1) << 36)
        | sample_rate
    )
    data = header + streaminfo + packed.to_bytes(8, "big") + b"\x00" * 16
    return data + b"\x00" * max(0, size - len(data))


def mp3_bytes(*, frames: int = 200) -> bytes:
    # MPEG-1 Layer III, 128 kbps, 44.1 kHz; one frame is 417 bytes.
    frame = bytes([0xFF, 0xFB, 0x90, 0x64]) + b"\x00" * 413
    return frame * frames


class NullSource(ByteSource):
    """No cover art is fetched in the offline harness."""

    def stream(self, url: str, start: int) -> ByteResponse:
        return ByteResponse(status=200, length=0, chunks=iter(()))


class FakeLyrics(LyricsSource):
    """Deterministic lyrics so sidecar assertions do not need the network."""

    def lrc(self, track: Track) -> str | None:
        return f"[00:00.00] {track.title}\n"


def _tagged(data: bytes, track: Track, extension: str) -> bytes:
    handle, name = tempfile.mkstemp(suffix=extension)
    os.close(handle)
    path = Path(name)
    try:
        path.write_bytes(data)
        _tags.apply(path, track, None, NullSource(), audio_format=extension)
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


def tagged_flac(
    track: Track, *, bit_depth: int = 16, sample_rate: int = 44_100
) -> bytes:
    return _tagged(
        flac_bytes(bit_depth=bit_depth, sample_rate=sample_rate),
        track,
        ".flac",
    )


def tagged_mp3(track: Track) -> bytes:
    return _tagged(mp3_bytes(), track, ".mp3")


def rar_bytes(files: dict[str, bytes]) -> bytes:
    """Build a real .rar fixture; tests skip when the rar tool is absent."""

    tool = shutil.which("rar")
    if tool is None:
        raise RuntimeError("rar is not installed")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        sources: list[str] = []
        for index, (name, payload) in enumerate(files.items()):
            relative = Path(name)
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            sources.append(str(relative))
        archive = root / "release.rar"
        subprocess.run(
            [tool, "a", "-idq", "-ep1", str(archive), *sources],
            cwd=root,
            check=True,
            capture_output=True,
        )
        return archive.read_bytes()


def zip_bytes(files: dict[str, bytes]) -> bytes:
    handle, name = tempfile.mkstemp(suffix=".zip")
    os.close(handle)
    path = Path(name)
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for member, payload in files.items():
                archive.writestr(member, payload)
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Torrent payload fixtures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TorrentFixture:
    """The files a fake completed torrent materialises into its save path."""

    name: str
    files: dict[str, bytes] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Fake Torznab server
# ---------------------------------------------------------------------------

EMPTY_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel><title>Fake Indexer</title></channel>
</rss>
"""

CAPS = """<?xml version="1.0" encoding="UTF-8"?>
<caps>
  <server version="1.0" title="Fake Indexer" />
  <limits><max>100</max></limits>
  <searching><search available="yes" supportedParams="q" /></searching>
  <categories />
</caps>
"""


def release_feed(
    title: str,
    info_hash: str,
    *,
    seeders: int = 10,
    size: int = 1_000_000,
    category: str = "3040",
) -> str:
    """A one-item Torznab document, for fixtures built at test time."""

    magnet = f"magnet:?xt=urn:btih:{info_hash}&amp;dn=Release"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel>
    <title>Fake Indexer</title>
    <item>
      <title>{title}</title>
      <guid>https://indexer.invalid/details/{info_hash}</guid>
      <link>{magnet}</link>
      <torznab:attr name="category" value="{category}" />
      <torznab:attr name="size" value="{size}" />
      <torznab:attr name="seeders" value="{seeders}" />
      <torznab:attr name="peers" value="1" />
      <torznab:attr name="infohash" value="{info_hash}" />
      <torznab:attr name="magneturl" value="{magnet}" />
    </item>
  </channel>
</rss>
"""


class FakeTorznabServer:
    """Serve fixture XML selected by a substring of the search query."""

    def __init__(self) -> None:
        self.routes: list[tuple[str, str]] = []
        self.requests: list[dict[str, Any]] = []
        self.fail_search_status: int | None = None
        self.fail_caps_status: int | None = None
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.01),
            daemon=True,
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    @property
    def api_url(self) -> str:
        return f"{self.url}/api"

    @property
    def hosts(self) -> set[str]:
        return {request["host"] for request in self.requests}

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def serve(self, query: str, xml: str) -> None:
        self.routes.append((query.casefold(), xml))

    def serve_file(self, query: str, path: Path) -> None:
        self.serve(query, Path(path).read_text(encoding="utf-8"))

    def _feed(self, query: str) -> str:
        lowered = query.casefold()
        for needle, xml in self.routes:
            if needle in lowered:
                return xml
        return EMPTY_FEED

    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                query = {
                    key: values[-1]
                    for key, values in parse_qs(
                        parts.query, keep_blank_values=True
                    ).items()
                }
                outer.requests.append(
                    {
                        "path": parts.path,
                        "query": query,
                        "host": self.headers.get("Host", ""),
                    }
                )
                if query.get("t") == "caps":
                    if outer.fail_caps_status is not None:
                        self._send(
                            outer.fail_caps_status, b"caps unavailable"
                        )
                        return
                    self._send(200, CAPS.encode())
                    return
                if outer.fail_search_status is not None:
                    self._send(
                        outer.fail_search_status, b"indexer unavailable"
                    )
                    return
                self._send(200, outer._feed(query.get("q", "")).encode())

            def _send(self, status: int, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler


# ---------------------------------------------------------------------------
# Fake qBittorrent Web API server
# ---------------------------------------------------------------------------


class FakeQBittorrentServer:
    """A loopback qBittorrent that materialises registered torrent fixtures."""

    def __init__(self, download_root: str | Path) -> None:
        self.download_root = Path(download_root)
        self.download_root.mkdir(parents=True, exist_ok=True)
        self.fixtures: dict[str, TorrentFixture] = {}
        self.auto_complete = True
        self.sessions: set[str] = set()
        self.torrents: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self.add_requests: list[dict[str, Any]] = []
        self.delete_requests: list[dict[str, Any]] = []
        self.login_calls = 0
        self.category_creates: list[tuple[str, str]] = []
        self.categories: dict[str, dict[str, str]] = {}
        self._added_on = int(time.time())
        self._session_counter = 0
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.01),
            daemon=True,
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    @property
    def hosts(self) -> set[str]:
        return {request["host"] for request in self.requests}

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def register(self, info_hash: str, fixture: TorrentFixture) -> None:
        self.fixtures[info_hash] = fixture

    def complete(self, info_hash: str) -> None:
        record = self.torrents[info_hash]
        record["state"] = "uploading"
        record["progress"] = 1.0
        record["completed"] = record["size"]
        record["amount_left"] = 0
        for item in record["files"]:
            item["progress"] = 1.0
            item["is_seed"] = True

    # -- request handling -------------------------------------------------
    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:
                outer._handle(self)

            def do_POST(self) -> None:
                outer._handle(self)

        return Handler

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        parts = urlsplit(handler.path)
        query = {
            key: values[-1]
            for key, values in parse_qs(
                parts.query, keep_blank_values=True
            ).items()
        }
        self.requests.append(
            {
                "method": handler.command,
                "path": parts.path,
                "query": query,
                "host": handler.headers.get("Host", ""),
                "headers": dict(handler.headers),
            }
        )
        if parts.path == "/api/v2/auth/login":
            self._login(handler, body)
            return
        if not self._authorized(handler):
            self._send(handler, 403, b"Forbidden")
            return
        if handler.command == "GET":
            self._get(handler, parts.path, query)
        elif handler.command == "POST":
            self._post(handler, parts.path, body)
        else:
            self._send(handler, 405, b"Method Not Allowed")

    def _authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        cookies = SimpleCookie(handler.headers.get("Cookie", ""))
        cookie = cookies.get("SID")
        return bool(cookie and cookie.value in self.sessions)

    def _login(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        self.login_calls += 1
        fields, _ = _parse_body(
            handler.headers.get("Content-Type", ""), body
        )
        if (
            fields.get("username") != QBIT_USERNAME
            or fields.get("password") != QBIT_PASSWORD
        ):
            self._send(handler, 200, b"Fails.")
            return
        self._session_counter += 1
        token = f"e2e-session-{self._session_counter}"
        self.sessions.add(token)
        self._send(
            handler,
            200,
            b"Ok.",
            headers={"Set-Cookie": f"SID={token}; path=/; HttpOnly"},
        )

    def _get(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        query: dict[str, str],
    ) -> None:
        if path == "/api/v2/app/version":
            self._send(handler, 200, b"v5.0.0")
            return
        if path == "/api/v2/torrents/info":
            records = list(self.torrents.values())
            if "hashes" in query:
                wanted = set(query["hashes"].split("|"))
                records = [
                    record for record in records if record["hash"] in wanted
                ]
            self._send_json(
                handler, [_public_record(record) for record in records]
            )
            return
        if path == "/api/v2/torrents/files":
            record = self.torrents.get(query.get("hash", ""))
            if record is None:
                self._send(handler, 404, b"Not Found")
                return
            self._send_json(handler, record["files"])
            return
        if path == "/api/v2/torrents/categories":
            self._send_json(handler, self.categories)
            return
        if path == "/api/v2/torrents/trackers":
            self._send_json(handler, [])
            return
        self._send(handler, 404, b"Not Found")

    def _post(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        body: bytes,
    ) -> None:
        fields, files = _parse_body(
            handler.headers.get("Content-Type", ""), body
        )
        if path == "/api/v2/torrents/add":
            self._add(handler, fields, files)
            return
        if path == "/api/v2/torrents/delete":
            info_hash = fields.get("hashes", "")
            delete_files = fields.get("deleteFiles") == "true"
            self.delete_requests.append(
                {"hashes": info_hash, "delete_files": delete_files}
            )
            record = self.torrents.pop(info_hash, None)
            if delete_files and record is not None:
                shutil.rmtree(
                    Path(record["content_path"]), ignore_errors=True
                )
            self._send(handler, 200, b"Ok.")
            return
        if path == "/api/v2/torrents/createCategory":
            category = fields.get("category", "")
            save_path = fields.get("savePath", "")
            self.category_creates.append((category, save_path))
            self.categories[category] = {
                "name": category,
                "savePath": save_path,
            }
            self._send(handler, 200, b"Ok.")
            return
        if path in {"/api/v2/torrents/pause", "/api/v2/torrents/stop"}:
            self._send(handler, 200, b"Ok.")
            return
        if path in {"/api/v2/torrents/resume", "/api/v2/torrents/start"}:
            self._send(handler, 200, b"Ok.")
            return
        self._send(handler, 404, b"Not Found")

    def _add(
        self,
        handler: BaseHTTPRequestHandler,
        fields: dict[str, str],
        files: list[tuple[str, str, bytes]],
    ) -> None:
        save_path = Path(fields.get("savepath") or self.download_root)
        info_hash: str | None = None
        name: str | None = None
        if files:
            payload = files[0][2]
            info_hash = info_hash_from_torrent(payload)
            name = _torrent_name(payload)
        else:
            url = (fields.get("urls") or "").splitlines()[0]
            if url.lower().startswith("magnet:?"):
                info_hash = info_hash_from_magnet(url)
                query = {
                    key: values[-1]
                    for key, values in parse_qs(
                        urlsplit(url).query, keep_blank_values=True
                    ).items()
                }
                name = query.get("dn")
        if info_hash is None:
            self._send(handler, 415, b"Torrent file is not valid")
            return

        fixture = self.fixtures.get(info_hash)
        if fixture is not None:
            name = fixture.name
        name = name or info_hash
        content_path = save_path / name
        file_names = self._materialise(content_path, fixture)
        record = self._add_record(
            info_hash,
            name=name,
            save_path=save_path,
            content_path=content_path,
            files=file_names,
        )
        self.add_requests.append(
            {
                "info_hash": info_hash,
                "name": name,
                "save_path": str(save_path),
                "fields": fields,
                "files": [item[1] for item in files],
            }
        )
        self._send(handler, 200, b"Ok.")

    def _materialise(
        self, content_path: Path, fixture: TorrentFixture | None
    ) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        if fixture is None:
            return files
        for relative, payload in fixture.files.items():
            target = content_path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            files.append(
                {
                    "name": f"{content_path.name}/{relative}",
                    "size": len(payload),
                    "progress": 1.0 if self.auto_complete else 0.0,
                    "priority": 1,
                    "is_seed": self.auto_complete,
                }
            )
        return files

    def _add_record(
        self,
        info_hash: str,
        *,
        name: str,
        save_path: Path,
        content_path: Path,
        files: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self._added_on += 1
        size = sum(int(item["size"]) for item in files) or 1
        progress = 1.0 if self.auto_complete else 0.0
        record: dict[str, Any] = {
            "hash": info_hash,
            "name": name,
            "state": "uploading" if self.auto_complete else "downloading",
            "progress": progress,
            "size": size,
            "completed": size if self.auto_complete else 0,
            "amount_left": 0 if self.auto_complete else size,
            "dlspeed": 0,
            "eta": 0,
            "num_seeds": 1,
            "num_leechs": 0,
            "num_complete": 1,
            "num_incomplete": 0,
            "save_path": str(save_path),
            "content_path": str(content_path),
            "category": "",
            "added_on": self._added_on,
            "error": None,
            "files": files,
        }
        self.torrents[info_hash] = record
        return record

    @staticmethod
    def _send(
        handler: BaseHTTPRequestHandler,
        status: int,
        payload: bytes,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(payload)

    @classmethod
    def _send_json(
        cls, handler: BaseHTTPRequestHandler, payload: object
    ) -> None:
        cls._send(
            handler,
            200,
            json.dumps(payload).encode(),
        )


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "files"}


def _parse_body(
    content_type: str, body: bytes
) -> tuple[dict[str, str], list[tuple[str, str, bytes]]]:
    if content_type.startswith("multipart/form-data"):
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: "
            + content_type.encode()
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + body
        )
        fields: dict[str, str] = {}
        files: list[tuple[str, str, bytes]] = []
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition") or ""
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename is not None:
                files.append((name, filename, payload))
            else:
                fields[name] = payload.decode("utf-8", "replace")
        return fields, files
    parsed = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items()}, []


def _torrent_name(data: bytes) -> str | None:
    from qobuz_downloader.torrent._qbittorrent import _torrent_name as name_of

    return name_of(data)


# ---------------------------------------------------------------------------
# Metadata fixtures
# ---------------------------------------------------------------------------


def _track(payload: dict[str, Any]) -> Track:
    return Track(**payload)


def _album(payload: dict[str, Any]) -> Album:
    return Album(**payload)


def load_platforms(directory: str | Path) -> dict[str, FakePlatform]:
    """Load the four platform fixtures into in-memory metadata adapters."""

    root = Path(directory)
    platforms: dict[str, FakePlatform] = {}

    spotify = json.loads((root / "spotify_playlist.json").read_text())
    playlist = Playlist(**spotify["playlist"])
    playlist_id = str(playlist.native_id or playlist.id)
    platforms["spotify"] = FakePlatform(
        "spotify",
        playlists={playlist_id: playlist},
        playlist_tracks={
            playlist_id: [_track(item) for item in spotify["tracks"]]
        },
    )

    qobuz = json.loads((root / "qobuz_album.json").read_text())
    qobuz_album = _album(qobuz["album"])
    qobuz_id = str(qobuz_album.native_id or qobuz_album.id)
    platforms["qobuz"] = FakePlatform(
        "qobuz",
        albums={qobuz_id: qobuz_album},
        album_tracks={
            qobuz_id: [_track(item) for item in qobuz["tracks"]]
        },
    )

    deezer = json.loads((root / "deezer_artist.json").read_text())
    artist = Artist(**deezer["artist"])
    artist_id = str(artist.native_id or artist.id)
    albums = [_album(item["album"]) for item in deezer["albums"]]
    album_tracks = {
        str(album.native_id or album.id): [
            _track(track)
            for track in deezer["albums"][index]["tracks"]
        ]
        for index, album in enumerate(albums)
    }
    platforms["deezer"] = FakePlatform(
        "deezer",
        artists={artist_id: artist},
        artist_albums={artist_id: albums},
        album_tracks=album_tracks,
    )

    tidal = json.loads((root / "tidal_track.json").read_text())
    tidal_track = _track(tidal["track"])
    tidal_id = str(tidal_track.native_id or tidal_track.id)
    platforms["tidal"] = FakePlatform(
        "tidal", tracks={tidal_id: tidal_track}
    )

    return platforms


def metadata_tracks(platforms: dict[str, FakePlatform]) -> dict[str, Track]:
    """The fixture tracks by title, for building torrent payloads."""

    qobuz = platforms["qobuz"]
    tracks: dict[str, Track] = {}
    for track in qobuz._album_tracks[  # type: ignore[attr-defined]
        "0060254746222"
    ]:
        tracks[track.title] = track
    tracks["Aurora Skies"] = platforms["tidal"]._tracks[  # type: ignore[attr-defined]
        "501"
    ]
    for album in platforms["deezer"]._artist_albums[  # type: ignore[attr-defined]
        "900001"
    ]:
        album_id = str(album.native_id or album.id)
        for track in platforms["deezer"]._album_tracks[  # type: ignore[attr-defined]
            album_id
        ]:
            tracks[track.title] = track
    return tracks
