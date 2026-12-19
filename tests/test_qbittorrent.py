"""Tests for the qBittorrent Web API client.

Every test runs against a small in-process fake qBittorrent server; no real
instance, tracker or indexer is contacted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
from email import policy
from email.parser import BytesParser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from jukebox.torrent import (
    AuthenticationError,
    QBittorrentClient,
    QBittorrentConfig,
    QBittorrentError,
    TorrentClient,
    TorrentComplete,
    TorrentFailure,
    TorrentFailureReason,
    TorrentSource,
    TorrentState,
    info_hash_from_magnet,
    info_hash_from_torrent,
    map_torrent_state,
    normalize_info_hash,
)
from jukebox.torrent._qbittorrent import _choose_new_torrent, _torrent_name

PASSWORD = "correct-horse-battery-staple"
SESSION_TOKEN = "sid-secret-token-1"
INDEXER_KEY = "indexer-secret-key"


# ---------------------------------------------------------------------------
# Torrent fixtures
# ---------------------------------------------------------------------------


def bencode(value: object) -> bytes:
    if isinstance(value, bool):
        raise TypeError("bool is not a bencode value")
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        encoded = b"d"
        for key in sorted(value, key=lambda item: item if isinstance(item, bytes) else item.encode()):
            raw_key = key if isinstance(key, bytes) else key.encode()
            encoded += bencode(raw_key) + bencode(value[key])
        return encoded + b"e"
    raise TypeError(type(value))


def torrent_bytes(name: str = "Album", payload: bytes = b"audio") -> bytes:
    info = {
        "name": name,
        "piece length": 16384,
        "pieces": b"\x00" * 20,
        "length": len(payload),
    }
    return bencode({"announce": "http://tracker.invalid/announce", "info": info})


def torrent_hash(data: bytes) -> str:
    value = info_hash_from_torrent(data)
    assert value is not None
    return value


# ---------------------------------------------------------------------------
# Fake qBittorrent server
# ---------------------------------------------------------------------------


class FakeQBittorrent:
    def __init__(
        self,
        *,
        username: str = "admin",
        password: str = PASSWORD,
        api_key: str | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.api_key = api_key
        self.sessions: set[str] = set()
        self.torrents: dict[str, dict[str, object]] = {}
        self.categories: dict[str, dict[str, str]] = {}
        self.deleted_data: set[str] = set()
        self.files_on_disk: dict[str, set[str]] = {}
        self.requests: list[dict[str, object]] = []
        self.add_requests: list[dict[str, object]] = []
        self.uploaded_torrents: list[tuple[str, bytes]] = []
        self.download_requests: list[dict[str, object]] = []
        self.category_creates: list[tuple[str, str]] = []
        self.tracker_messages: dict[str, str] = {}
        self.magnet_names: dict[str, str] = {}
        self.url_torrents: dict[str, tuple[str, str]] = {}
        self.default_save_path = "/downloads"
        self.preferences_payload: dict[str, object] = {
            "dl_limit": 0,
            "alt_dl_limit": 8192,
            "scheduler_enabled": False,
            "schedule_from": 480,
            "schedule_to": 1200,
            "max_active_downloads": 5,
            "queueing_enabled": True,
            "dht": True,
            "pex": True,
            "lsd": True,
            "listen_port": 6881,
        }
        self.transfer_payload: dict[str, object] = {
            "connection_status": "connected",
            "dl_info_speed": 0,
        }
        self.torrent_payload: bytes | None = None
        self.magnet_redirect: str | None = None
        self.add_ack_json: dict[str, object] | None = None
        self.duplicate_conflict = False
        self.file_priorities: list[tuple[str, str, str]] = []
        self.indexer_key = INDEXER_KEY
        self.login_calls = 0
        self.banned = False
        self.fail_login = False
        self.require_auth = True
        self.legacy_actions = False
        self.errors: list[str] = []
        self._added_on = int(time.time())
        self._session_counter = 0
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.01),
            daemon=True,
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def _handler(self, *args, **kwargs) -> BaseHTTPRequestHandler:
        return _Handler(self, *args, **kwargs)

    def invalidate_sessions(self) -> None:
        self.sessions.clear()

    def next_added_on(self) -> int:
        self._added_on += 1
        return self._added_on

    def add_torrent(
        self,
        info_hash: str,
        name: str,
        *,
        save_path: str = "/downloads",
        category: str = "",
        state: str = "downloading",
        progress: float = 0.0,
        size: int = 1000,
        added_on: int | None = None,
        files: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        done = int(progress * size)
        record: dict[str, object] = {
            "hash": info_hash,
            "name": name,
            "state": state,
            "progress": progress,
            "size": size,
            "completed": done,
            "amount_left": size - done,
            "dlspeed": 0,
            "eta": 0,
            "num_seeds": 0,
            "num_leechs": 0,
            "num_complete": 0,
            "num_incomplete": 0,
            "save_path": save_path,
            "content_path": f"{save_path}/{name}",
            "category": category,
            "added_on": added_on if added_on is not None else self.next_added_on(),
            "error": None,
        }
        if files is None:
            files = [
                {
                    "name": f"{name}/01 - Track.flac",
                    "size": size,
                    "progress": progress,
                    "priority": 1,
                    "is_seed": progress >= 1.0,
                }
            ]
        record["files"] = files
        self.torrents[info_hash] = record
        self.files_on_disk[info_hash] = {
            str(item["name"]) for item in files if isinstance(item, dict)
        }
        return record

    def set_state(
        self,
        info_hash: str,
        state: str,
        *,
        progress: float | None = None,
        error: str | None = None,
        dlspeed: int | None = None,
        eta: int | None = None,
    ) -> None:
        record = self.torrents[info_hash]
        record["state"] = state
        if progress is not None:
            record["progress"] = progress
            size = int(record["size"])
            done = int(progress * size)
            record["completed"] = done
            record["amount_left"] = size - done
            for item in record["files"]:  # type: ignore[union-attr]
                item["progress"] = progress
                item["is_seed"] = progress >= 1.0
        if error is not None:
            record["error"] = error
        if dlspeed is not None:
            record["dlspeed"] = dlspeed
        if eta is not None:
            record["eta"] = eta

    def complete(self, info_hash: str) -> None:
        self.set_state(info_hash, "uploading", progress=1.0, dlspeed=0, eta=0)

    # -- request handling -------------------------------------------------
    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        parts = urlsplit(handler.path)
        path = parts.path
        query = {
            key: values[-1]
            for key, values in parse_qs(parts.query, keep_blank_values=True).items()
        }
        self.requests.append(
            {
                "method": handler.command,
                "path": path,
                "query": query,
                "headers": dict(handler.headers),
                "body": body,
            }
        )
        try:
            self._dispatch(handler, path, query, body)
        except Exception as error:  # pragma: no cover - a test failure aid
            self.errors.append(repr(error))
            self._send(handler, 500, f"fake server error: {error}")

    def _dispatch(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        query: dict[str, str],
        body: bytes,
    ) -> None:
        if path == "/api/v2/auth/login":
            self._login(handler, body)
            return
        if path.startswith("/private/") or path.startswith("/public/"):
            self._serve_torrent(handler, path, query)
            return
        if not self._authorized(handler):
            self._send(handler, 403, "Forbidden")
            return

        if handler.command == "GET":
            self._get(handler, path, query)
        elif handler.command == "POST":
            self._post(handler, path, body)
        else:
            self._send(handler, 405, "Method Not Allowed")

    def _authorized(self, handler: BaseHTTPRequestHandler) -> bool:
        if not self.require_auth:
            return True
        if self.api_key is not None:
            return handler.headers.get("Authorization") == f"Bearer {self.api_key}"
        cookies = SimpleCookie(handler.headers.get("Cookie", ""))
        cookie = cookies.get("SID")
        return bool(cookie and cookie.value in self.sessions)

    def _login(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        self.login_calls += 1
        fields, _ = _parse_body(handler.headers.get("Content-Type", ""), body)
        if self.banned:
            self._send(handler, 403, "Your IP has been banned")
            return
        if (
            self.fail_login
            or fields.get("username") != self.username
            or fields.get("password") != self.password
        ):
            self._send(handler, 200, "Fails.")
            return
        self._session_counter += 1
        token = f"sid-secret-token-{self._session_counter}"
        self.sessions.add(token)
        self._send(
            handler,
            200,
            "Ok.",
            headers={"Set-Cookie": f"SID={token}; path=/; HttpOnly"},
        )

    def _serve_torrent(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        query: dict[str, str],
    ) -> None:
        self.download_requests.append(
            {"path": path, "query": query, "headers": dict(handler.headers)}
        )
        if path.startswith("/private/") and query.get("apikey") != self.indexer_key:
            self._send(handler, 401, "Unauthorized")
            return
        if self.magnet_redirect is not None:
            self._send(handler, 302, "", headers={"Location": self.magnet_redirect})
            return
        if self.torrent_payload is None:
            self._send(handler, 404, "Not Found")
            return
        self._send(
            handler,
            200,
            self.torrent_payload,
            content_type="application/x-bittorrent",
        )

    def _get(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        query: dict[str, str],
    ) -> None:
        if path == "/api/v2/torrents/info":
            records = list(self.torrents.values())
            if "hashes" in query:
                wanted = set(query["hashes"].split("|"))
                records = [
                    record for record in records if record["hash"] in wanted
                ]
            self._send_json(handler, [_public_record(record) for record in records])
            return
        if path == "/api/v2/torrents/files":
            record = self.torrents.get(query.get("hash", ""))
            if record is None:
                self._send(handler, 404, "Not Found")
                return
            self._send_json(handler, record["files"])
            return
        if path == "/api/v2/torrents/categories":
            self._send_json(handler, self.categories)
            return
        if path == "/api/v2/torrents/trackers":
            info_hash = query.get("hash", "")
            message = self.tracker_messages.get(info_hash, "")
            self._send_json(
                handler,
                [
                    {
                        "url": "http://tracker.invalid/announce?passkey=tracker-secret",
                        "status": 4 if message else 2,
                        "tier": 0,
                        "msg": message,
                    }
                ],
            )
            return
        if path == "/api/v2/app/version":
            self._send(handler, 200, "v5.0.0")
            return
        if path == "/api/v2/app/preferences":
            self._send_json(handler, self.preferences_payload)
            return
        if path == "/api/v2/transfer/info":
            self._send_json(handler, self.transfer_payload)
            return
        self._send(handler, 404, "Not Found")

    def _post(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        body: bytes,
    ) -> None:
        fields, files = _parse_body(handler.headers.get("Content-Type", ""), body)
        if path == "/api/v2/torrents/add":
            self._add(handler, fields, files)
            return
        if path == "/api/v2/torrents/createCategory":
            category = fields.get("category", "")
            save_path = fields.get("savePath", "")
            self.category_creates.append((category, save_path))
            self.categories[category] = {"name": category, "savePath": save_path}
            self._send(handler, 200, "Ok.")
            return
        if path == "/api/v2/torrents/filePrio":
            self.file_priorities.append(
                (fields.get("hash", ""), fields.get("id", ""), fields.get("priority", ""))
            )
            self._send(handler, 200, "Ok.")
            return
        if path == "/api/v2/torrents/delete":
            info_hash = fields.get("hashes", "")
            delete_files = fields.get("deleteFiles") == "true"
            self.torrents.pop(info_hash, None)
            if delete_files:
                self.deleted_data.add(info_hash)
                self.files_on_disk.pop(info_hash, None)
            self._send(handler, 200, "Ok.")
            return
        if path in {
            "/api/v2/torrents/pause",
            "/api/v2/torrents/stop",
        }:
            if path.endswith("/pause") and self.legacy_actions:
                self._send(handler, 404, "Not Found")
                return
            self._set_action(handler, fields, "paused")
            return
        if path in {
            "/api/v2/torrents/resume",
            "/api/v2/torrents/start",
        }:
            if path.endswith("/resume") and self.legacy_actions:
                self._send(handler, 404, "Not Found")
                return
            self._set_action(handler, fields, "resumed")
            return
        self._send(handler, 404, "Not Found")

    def _set_action(
        self,
        handler: BaseHTTPRequestHandler,
        fields: dict[str, str],
        action: str,
    ) -> None:
        info_hash = fields.get("hashes", "")
        record = self.torrents.get(info_hash)
        if record is not None:
            progress = float(record["progress"])
            if action == "paused":
                record["state"] = "pausedUP" if progress >= 1.0 else "pausedDL"
            else:
                record["state"] = "uploading" if progress >= 1.0 else "downloading"
        self._send(handler, 200, "Ok.")

    def _add(
        self,
        handler: BaseHTTPRequestHandler,
        fields: dict[str, str],
        files: list[tuple[str, str, bytes]],
    ) -> None:
        self.add_requests.append({"fields": fields, "files": files})
        save_path = fields.get("savepath") or self.default_save_path
        category = fields.get("category", "")
        state = "pausedDL" if fields.get("paused") == "true" else "downloading"
        if files:
            _, filename, payload = files[0]
            self.uploaded_torrents.append((filename, payload))
            info_hash = info_hash_from_torrent(payload)
            name = _torrent_name(payload) or "Uploaded Album"
            if info_hash is None:
                self._send(handler, 415, "Torrent file is not valid")
                return
            if self.duplicate_conflict and info_hash in self.torrents:
                self._send(handler, 409, "Conflict")
                return
            self.add_torrent(
                info_hash,
                name,
                save_path=save_path,
                category=category,
                state=state,
            )
            self._ack_add(handler)
            return

        urls = fields.get("urls", "")
        url = urls.splitlines()[0] if urls else ""
        if url.lower().startswith("magnet:?"):
            info_hash = info_hash_from_magnet(url)
            if info_hash is None:
                self._send(handler, 415, "Torrent file is not valid")
                return
            query = {
                key: values[-1]
                for key, values in parse_qs(
                    urlsplit(url).query, keep_blank_values=True
                ).items()
            }
            name = self.magnet_names.get(
                info_hash, query.get("dn", "Magnet Album")
            )
        elif url:
            info_hash, name = self.url_torrents.get(
                url, (hashlib.sha1(url.encode()).hexdigest(), "URL Album")
            )
            if self.duplicate_conflict and info_hash in self.torrents:
                self._send(handler, 409, "Conflict")
                return
        else:
            self._send(handler, 400, "Bad Request")
            return
        self.add_torrent(
            info_hash,
            name,
            save_path=save_path,
            category=category,
            state=state,
        )
        self._ack_add(handler)

    def _ack_add(self, handler: BaseHTTPRequestHandler) -> None:
        if self.add_ack_json is not None:
            self._send_json(handler, self.add_ack_json)
            return
        self._send(handler, 200, "Ok.")

    @staticmethod
    def _send(
        handler: BaseHTTPRequestHandler,
        status: int,
        body: str | bytes,
        *,
        content_type: str = "text/plain; charset=utf-8",
        headers: dict[str, str] | None = None,
    ) -> None:
        payload = body.encode() if isinstance(body, str) else body
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(payload)

    @classmethod
    def _send_json(cls, handler: BaseHTTPRequestHandler, payload: object) -> None:
        cls._send(
            handler,
            200,
            json.dumps(payload),
            content_type="application/json",
        )


class _Handler(BaseHTTPRequestHandler):
    def __init__(self, fake: FakeQBittorrent, *args, **kwargs) -> None:
        self.fake = fake
        super().__init__(*args, **kwargs)

    def log_message(self, *args) -> None:
        return

    def do_GET(self) -> None:
        self.fake._handle(self)

    def do_POST(self) -> None:
        self.fake._handle(self)


def _public_record(record: dict[str, object]) -> dict[str, object]:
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


@pytest.fixture
def fake():
    server = FakeQBittorrent()
    yield server
    server.close()


def config(fake: FakeQBittorrent, **overrides) -> QBittorrentConfig:
    values = {
        "url": fake.url,
        "username": fake.username,
        "password": fake.password,
        "poll_interval": 0.01,
        "timeout": 2.0,
        "completion_timeout": 2.0,
    }
    values.update(overrides)
    return QBittorrentConfig(**values)


@pytest.fixture
def client(fake):
    instance = QBittorrentClient(config(fake))
    yield instance
    instance.close()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_login_reuses_the_cookie_across_requests(client, fake):
    assert client.status("a" * 40) is None
    assert fake.login_calls == 1
    login = next(
        request for request in fake.requests if request["path"] == "/api/v2/auth/login"
    )
    headers = {key.lower(): value for key, value in login["headers"].items()}
    assert headers.get("referer") == fake.url
    assert headers.get("origin") == fake.url

    assert client.status("a" * 40) is None
    assert fake.login_calls == 1


def test_version_logs_in_and_returns_the_application_version(client, fake):
    assert client.version() == "v5.0.0"
    assert fake.login_calls == 1


def test_preferences_and_transfer_info_are_read(client, fake):
    fake.preferences_payload["max_active_downloads"] = 2
    fake.transfer_payload["connection_status"] = "firewalled"

    assert client.preferences()["max_active_downloads"] == 2
    assert client.transfer_info()["connection_status"] == "firewalled"
    assert fake.login_calls == 1


def test_expired_session_reauthenticates_and_retries(client, fake):
    handle = client.add(TorrentSource.magnet(
        "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Album"
    ))
    assert fake.login_calls == 1

    fake.invalidate_sessions()
    status = client.status(handle.info_hash)

    assert status is not None
    assert status.name == "Album"
    assert fake.login_calls == 2


def test_bad_credentials_are_reported_without_the_password(fake):
    instance = QBittorrentClient(
        config(fake, password="wrong-password-that-must-not-leak")
    )
    try:
        with pytest.raises(AuthenticationError) as caught:
            instance.status("a" * 40)
    finally:
        instance.close()

    assert "rejected" in str(caught.value).lower()
    assert "wrong-password-that-must-not-leak" not in str(caught.value)
    assert "wrong-password-that-must-not-leak" not in repr(caught.value)


def test_banned_login_is_a_clear_credential_error(fake):
    fake.banned = True
    instance = QBittorrentClient(config(fake))
    try:
        with pytest.raises(AuthenticationError) as caught:
            instance.status("a" * 40)
    finally:
        instance.close()

    assert "banned" in str(caught.value).lower()
    assert PASSWORD not in str(caught.value)


def test_api_key_skips_login_and_is_sent_as_bearer(fake):
    fake.api_key = "qbt_secret_api_key_1234567890"
    instance = QBittorrentClient(
        config(fake, username=None, password=None, api_key=fake.api_key)
    )
    try:
        assert instance.status("a" * 40) is None
    finally:
        instance.close()

    assert fake.login_calls == 0
    assert any(
        request["headers"].get("Authorization") == f"Bearer {fake.api_key}"
        for request in fake.requests
    )


def test_invalid_api_key_is_reported_without_the_key(fake):
    fake.api_key = "qbt_secret_api_key_1234567890"
    instance = QBittorrentClient(
        config(fake, username=None, password=None, api_key="qbt_wrong_key_000000")
    )
    try:
        with pytest.raises(AuthenticationError) as caught:
            instance.status("a" * 40)
    finally:
        instance.close()

    assert "qbt_wrong_key_000000" not in str(caught.value)


def test_config_from_environment_and_repr_hides_secrets():
    env = {
        "QBITTORRENT_URL": "http://127.0.0.1:8080/",
        "QBITTORRENT_USERNAME": "admin",
        "QBITTORRENT_PASSWORD": PASSWORD,
        "QBITTORRENT_CATEGORY": "music",
        "QBITTORRENT_SAVE_PATH": "/downloads",
        "QBITTORRENT_TIMEOUT": "5",
        "QBITTORRENT_POLL_INTERVAL": "0.5",
        "QBITTORRENT_COMPLETION_TIMEOUT": "60",
        "QBITTORRENT_STALL_TIMEOUT": "30",
    }
    parsed = QBittorrentConfig.from_env(env)

    assert parsed.url == "http://127.0.0.1:8080"
    assert parsed.origin == "http://127.0.0.1:8080"
    assert parsed.category == "music"
    assert parsed.save_path == "/downloads"
    assert parsed.timeout == 5
    assert parsed.poll_interval == 0.5
    assert parsed.completion_timeout == 60
    assert parsed.stall_timeout == 30
    assert PASSWORD not in repr(parsed)

    with pytest.raises(ValueError):
        QBittorrentConfig.from_env({})
    with pytest.raises(ValueError):
        QBittorrentConfig.from_env({"QBITTORRENT_URL": "http://127.0.0.1:8080"})
    with pytest.raises(ValueError):
        QBittorrentConfig(url="ftp://127.0.0.1:8080", username="u", password="p")

    keyed = QBittorrentConfig(
        url="http://127.0.0.1:8080",
        api_key="  qbt_secret_api_key_1234567890  ",
    )
    assert keyed.api_key == "qbt_secret_api_key_1234567890"
    assert "qbt_secret_api_key_1234567890" not in repr(keyed)


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------


def test_info_hash_from_magnet_accepts_hex_and_base32():
    raw = bytes.fromhex("ab" * 20)
    hex_hash = raw.hex()
    base32_hash = base64.b32encode(raw).decode().rstrip("=")

    assert info_hash_from_magnet(f"magnet:?xt=urn:btih:{hex_hash}") == hex_hash
    assert (
        info_hash_from_magnet(f"magnet:?xt=urn:btih:{base32_hash}") == hex_hash
    )
    assert (
        info_hash_from_magnet(f"magnet:?xt=urn:btih:{hex_hash.upper()}") == hex_hash
    )
    assert info_hash_from_magnet("magnet:?dn=no-hash") is None
    assert info_hash_from_magnet("http://example.invalid/x") is None
    assert normalize_info_hash(base32_hash) == hex_hash


@pytest.mark.parametrize(
    "bad_hash",
    [
        "0x" + "0" * 38,
        "0" * 38 + "__",
        "g" * 40,
        "0" * 32,
        "8" * 32,
    ],
)
def test_normalize_info_hash_rejects_non_hex_and_non_base32_values(bad_hash):
    assert normalize_info_hash(bad_hash) is None


def test_choose_new_torrent_does_not_adopt_an_unrelated_single_candidate():
    unrelated = {
        "name": "Other Artist - Other Album",
        "hash": "b" * 40,
        "added_on": 100,
    }

    assert (
        _choose_new_torrent(
            [unrelated], "artist me album mine", "My Album"
        )
        is None
    )


def test_choose_new_torrent_still_matches_a_known_name():
    matching = {"name": "My Album", "hash": "a" * 40, "added_on": 100}

    assert (
        _choose_new_torrent([matching], "my album", "My Album") is matching
    )


def test_choose_new_torrent_single_candidate_fallback_only_without_a_name():
    only = {"name": "Whatever", "hash": "c" * 40, "added_on": 100}

    assert _choose_new_torrent([only], None, None) is only


def test_info_hash_from_torrent_is_sha1_of_the_info_dictionary():
    data = torrent_bytes("Album")
    expected = hashlib.sha1(
        bencode(
            {
                "name": "Album",
                "piece length": 16384,
                "pieces": b"\x00" * 20,
                "length": 5,
            }
        )
    ).hexdigest()

    assert info_hash_from_torrent(data) == expected
    assert info_hash_from_torrent(b"not bencoded") is None
    assert info_hash_from_torrent(b"d4:infoi1e") is None
    assert info_hash_from_torrent(b"d4:info4:abcd") is None


def test_info_hash_from_torrent_rejects_deeply_nested_bencode():
    # Regression for #26: the recursive parser used to exhaust Python's own
    # recursion limit and raise RecursionError instead of returning None.
    data = b"d4:info" + b"d" * 1_000

    assert info_hash_from_torrent(data) is None
    assert _torrent_name(data) is None


def test_info_hash_from_torrent_accepts_reasonable_nesting():
    nested = b"i0e"
    for _ in range(32):
        nested = b"d1:n" + nested + b"e"
    info = b"d4:name5:Album7:padding" + nested + b"e"
    data = b"d4:info" + info + b"e"

    assert info_hash_from_torrent(data) == hashlib.sha1(info).hexdigest()
    assert _torrent_name(data) == "Album"


# ---------------------------------------------------------------------------
# Adding
# ---------------------------------------------------------------------------


def test_add_magnet_sends_options_and_creates_the_category(fake):
    fake.categories = {}
    instance = QBittorrentClient(
        config(fake, category="music", save_path="/downloads/music")
    )
    magnet = "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=Album"
    try:
        handle = instance.add(TorrentSource.magnet(magnet, name="Album"))
    finally:
        instance.close()

    assert handle.info_hash == "c" * 40
    assert handle.name == "Album"
    assert fake.category_creates == [("music", "/downloads/music")]
    request = fake.add_requests[-1]["fields"]
    assert request["urls"] == magnet
    assert request["savepath"] == "/downloads/music"
    assert request["category"] == "music"
    assert request["paused"] == "false"
    assert request["sequentialDownload"] == "false"
    assert request["firstLastPiecePrio"] == "false"
    assert request["autoTMM"] == "false"
    assert fake.torrents["c" * 40]["category"] == "music"
    assert fake.torrents["c" * 40]["save_path"] == "/downloads/music"

    # A second add reuses the category instead of creating it again.
    instance = QBittorrentClient(
        config(fake, category="music", save_path="/downloads/music")
    )
    try:
        instance.add(TorrentSource.magnet(
            "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=Second"
        ))
    finally:
        instance.close()
    assert len(fake.category_creates) == 1


def test_add_magnet_can_start_paused_and_with_sequential_options(fake):
    instance = QBittorrentClient(config(fake))
    magnet = "magnet:?xt=urn:btih:" + "e" * 40 + "&dn=Paused"
    try:
        handle = instance.add(
            TorrentSource.magnet(magnet),
            paused=True,
            sequential_download=True,
            first_last_piece_prio=True,
        )
        status = instance.status(handle.info_hash)
    finally:
        instance.close()

    fields = fake.add_requests[-1]["fields"]
    assert fields["paused"] == "true"
    assert fields["sequentialDownload"] == "true"
    assert fields["firstLastPiecePrio"] == "true"
    assert status is not None
    assert status.state is TorrentState.STALLED
    assert status.raw_state == "pausedDL"


def test_add_torrent_file_uploads_multipart_bytes(fake):
    data = torrent_bytes("Uploaded Album")
    expected = torrent_hash(data)
    instance = QBittorrentClient(
        config(fake, save_path="/downloads", category="music")
    )
    try:
        handle = instance.add(TorrentSource.torrent_file(data, name="Uploaded Album"))
    finally:
        instance.close()

    assert handle.info_hash == expected
    assert handle.name == "Uploaded Album"
    assert fake.uploaded_torrents
    filename, payload = fake.uploaded_torrents[0]
    assert filename.endswith(".torrent")
    assert payload == data
    fields = fake.add_requests[-1]["fields"]
    assert "urls" not in fields
    assert fields["savepath"] == "/downloads"
    assert fields["category"] == "music"
    assert fake.torrents[expected]["name"] == "Uploaded Album"
    assert fake.torrents[expected]["category"] == "music"


def test_add_rejects_a_deeply_nested_torrent_file_without_recursing(fake):
    # Regression for #26: add() must raise its documented QBittorrentError,
    # never leak a RecursionError from the bencode parser.
    data = b"d4:info" + b"d" * 1_000
    instance = QBittorrentClient(config(fake))
    try:
        with pytest.raises(QBittorrentError) as caught:
            instance.add(TorrentSource.torrent_file(data))
    finally:
        instance.close()

    assert "info hash" in str(caught.value)
    assert not fake.uploaded_torrents


def test_add_adopts_a_torrent_that_is_already_in_the_session(fake):
    data = torrent_bytes("Dup Album")
    info_hash = torrent_hash(data)
    fake.add_torrent(info_hash, "Dup Album")
    fake.duplicate_conflict = True

    instance = QBittorrentClient(config(fake))
    try:
        handle = instance.add(TorrentSource.torrent_file(data))
    finally:
        instance.close()

    assert handle.info_hash == info_hash


def test_set_file_priorities_groups_indexes_by_priority(fake):
    info_hash = "a" * 40
    instance = QBittorrentClient(config(fake))
    try:
        instance.set_file_priorities(info_hash, {0: 0, 2: 0, 1: 1, 3: 1})
    finally:
        instance.close()

    assert sorted(fake.file_priorities) == sorted(
        [
            (info_hash, "0|2", "0"),
            (info_hash, "1|3", "1"),
        ]
    )


def test_add_accepts_the_qbittorrent_5_json_acknowledgement(fake):
    data = torrent_bytes("Modern Album")
    expected = torrent_hash(data)
    fake.add_ack_json = {
        "added_torrent_ids": [expected],
        "success_count": 1,
        "failure_count": 0,
        "pending_count": 0,
    }
    instance = QBittorrentClient(config(fake))
    try:
        handle = instance.add(TorrentSource.torrent_file(data))
    finally:
        instance.close()

    assert handle.info_hash == expected


def test_add_rejects_a_json_acknowledgement_with_failures(fake):
    data = torrent_bytes("Modern Album")
    fake.add_ack_json = {
        "added_torrent_ids": [],
        "success_count": 0,
        "failure_count": 1,
        "pending_count": 0,
    }
    instance = QBittorrentClient(config(fake))
    try:
        with pytest.raises(QBittorrentError):
            instance.add(TorrentSource.torrent_file(data))
    finally:
        instance.close()


def test_private_torrent_url_is_fetched_without_the_qbittorrent_cookie(fake):
    data = torrent_bytes("Private Album")
    expected = torrent_hash(data)
    fake.torrent_payload = data
    url = f"{fake.url}/private/private.torrent?apikey={INDEXER_KEY}"
    instance = QBittorrentClient(config(fake))
    try:
        handle = instance.add(TorrentSource.torrent_url(url, name="Private Album"))
    finally:
        instance.close()

    assert handle.info_hash == expected
    assert fake.uploaded_torrents[0][1] == data
    assert "urls" not in fake.add_requests[-1]["fields"]
    download = fake.download_requests[-1]
    assert download["path"] == "/private/private.torrent"
    assert "Cookie" not in download["headers"]
    assert "Authorization" not in download["headers"]


def test_private_torrent_url_redirecting_to_a_magnet_adds_the_magnet(fake):
    # Prowlarr answers a magnet-only release with a redirect to magnet:.
    # httpx cannot follow that itself, so the client must resolve it and hand
    # the magnet to qBittorrent instead of failing with UnsupportedProtocol.
    magnet_hash = "3" * 40
    magnet = f"magnet:?xt=urn:btih:{magnet_hash}&dn=Knaben+Release"
    fake.magnet_redirect = magnet
    url = f"{fake.url}/private/knaben.torrent?apikey={INDEXER_KEY}"
    instance = QBittorrentClient(config(fake))
    try:
        handle = instance.add(TorrentSource.torrent_url(url, name="Knaben Release"))
    finally:
        instance.close()

    assert handle.info_hash == magnet_hash
    assert fake.add_requests[-1]["fields"]["urls"] == magnet
    assert not fake.uploaded_torrents
    assert "Cookie" not in fake.download_requests[-1]["headers"]


def test_private_torrent_download_error_redacts_the_indexer_key(fake):
    fake.torrent_payload = None
    url = f"{fake.url}/private/private.torrent?apikey={INDEXER_KEY}"
    instance = QBittorrentClient(config(fake))
    try:
        with pytest.raises(QBittorrentError) as caught:
            instance.add(TorrentSource.torrent_url(url))
    finally:
        instance.close()

    assert INDEXER_KEY not in str(caught.value)
    assert INDEXER_KEY not in repr(caught.value)


def test_public_torrent_url_is_handed_to_qbittorrent_and_hash_resolved(fake):
    url = f"{fake.url}/public/album.torrent"
    expected = "f" * 40
    fake.url_torrents[url] = (expected, "URL Album")
    instance = QBittorrentClient(config(fake))
    try:
        handle = instance.add(TorrentSource.torrent_url(url, name="URL Album"))
    finally:
        instance.close()

    assert handle.info_hash == expected
    assert handle.name == "URL Album"
    assert fake.add_requests[-1]["fields"]["urls"] == url
    assert not fake.uploaded_torrents


def test_add_accepts_a_raw_magnet_string_and_torrent_bytes(fake):
    instance = QBittorrentClient(config(fake))
    try:
        magnet_hash = "2" * 40
        magnet = instance.add(
            "magnet:?xt=urn:btih:" + magnet_hash + "&dn=Raw Magnet"
        )
        data = torrent_bytes("Raw Bytes")
        uploaded = instance.add(data)
    finally:
        instance.close()

    assert magnet.info_hash == magnet_hash
    assert magnet.name == "Raw Magnet"
    assert uploaded.info_hash == torrent_hash(data)
    assert uploaded.name == "Raw Bytes"


def test_torrent_file_hash_is_stable_across_a_reconnect(fake):
    data = torrent_bytes("Stable Album")
    expected = torrent_hash(data)

    first = QBittorrentClient(config(fake))
    try:
        handle = first.add(data)
    finally:
        first.close()

    fake.invalidate_sessions()
    second = QBittorrentClient(config(fake))
    try:
        status = second.status(handle.info_hash)
    finally:
        second.close()

    assert status is not None
    assert status.info_hash == expected
    assert status.name == "Stable Album"


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("error", TorrentState.ERROR),
        ("missingFiles", TorrentState.MISSING_FILES),
        ("uploading", TorrentState.SEEDING),
        ("pausedUP", TorrentState.COMPLETE),
        ("stoppedUP", TorrentState.COMPLETE),
        ("queuedUP", TorrentState.COMPLETE),
        ("stalledUP", TorrentState.SEEDING),
        ("checkingUP", TorrentState.CHECKING),
        ("forcedUP", TorrentState.SEEDING),
        ("allocating", TorrentState.QUEUED),
        ("downloading", TorrentState.DOWNLOADING),
        ("metaDL", TorrentState.DOWNLOADING),
        ("forcedMetaDL", TorrentState.DOWNLOADING),
        ("pausedDL", TorrentState.STALLED),
        ("stoppedDL", TorrentState.STALLED),
        ("queuedDL", TorrentState.QUEUED),
        ("queuedForChecking", TorrentState.QUEUED),
        ("stalledDL", TorrentState.STALLED),
        ("checkingDL", TorrentState.CHECKING),
        ("forcedDL", TorrentState.DOWNLOADING),
        ("checkingResumeData", TorrentState.CHECKING),
        ("moving", TorrentState.CHECKING),
        ("unknown", TorrentState.QUEUED),
    ],
)
def test_every_qbittorrent_state_maps_to_an_internal_state(raw, expected):
    assert map_torrent_state(raw) == expected


def test_status_exposes_progress_speed_eta_peers_and_paths(fake, client):
    info_hash = "1" * 40
    record = fake.add_torrent(
        info_hash,
        "Album",
        save_path="/downloads/music",
        category="music",
        progress=0.5,
        size=1000,
    )
    record.update(
        {
            "dlspeed": 1234,
            "eta": 60,
            "num_seeds": 3,
            "num_leechs": 2,
            "num_complete": 10,
            "num_incomplete": 20,
        }
    )

    status = client.status(info_hash)

    assert status is not None
    assert status.info_hash == info_hash
    assert status.name == "Album"
    assert status.state is TorrentState.DOWNLOADING
    assert status.raw_state == "downloading"
    assert status.progress == 0.5
    assert status.bytes_done == 500
    assert status.bytes_total == 1000
    assert status.download_speed == 1234
    assert status.eta_seconds == 60
    assert status.seeds == 3
    assert status.leechers == 2
    assert status.peers == 5
    assert status.swarm_seeds == 10
    assert status.swarm_leechers == 20
    assert status.save_path == Path("/downloads/music")
    assert status.content_path == Path("/downloads/music/Album")
    assert status.category == "music"
    assert status.error is None
    assert not status.is_complete


def test_infinite_eta_is_normalized_to_none(fake, client):
    info_hash = "2" * 40
    record = fake.add_torrent(info_hash, "Album", progress=0.1)
    record["eta"] = 8640000

    status = client.status(info_hash)

    assert status is not None
    assert status.eta_seconds is None


def test_error_and_missing_files_expose_the_qbittorrent_message(fake, client):
    error_hash = "3" * 40
    fake.add_torrent(error_hash, "Error Album", state="error")
    fake.set_state(error_hash, "error", error="disk full")

    missing_hash = "4" * 40
    fake.add_torrent(missing_hash, "Missing Album", state="missingFiles")
    fake.tracker_messages[missing_hash] = "files disappeared"

    error_status = client.status(error_hash)
    missing_status = client.status(missing_hash)

    assert error_status is not None
    assert error_status.state is TorrentState.ERROR
    assert error_status.error == "disk full"
    assert missing_status is not None
    assert missing_status.state is TorrentState.MISSING_FILES
    assert missing_status.error == "files disappeared"
    assert "tracker-secret" not in (missing_status.error or "")


def test_error_without_a_detail_still_has_a_state_string(fake):
    instance = QBittorrentClient(config(fake))
    try:
        info_hash = "5" * 40
        fake.add_torrent(info_hash, "Bare Error", state="error")
        status = instance.status(info_hash)
        failure = instance.wait(info_hash, timeout=1.0, poll_interval=0.01)
    finally:
        instance.close()

    assert status is not None
    assert status.error == "qBittorrent state: error"
    assert isinstance(failure, TorrentFailure)
    assert failure.error == "qBittorrent state: error"


def test_unknown_hash_has_no_status_and_no_files(client):
    assert client.status("5" * 40) is None
    assert client.files("5" * 40) == []


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def test_files_returns_relative_safe_names(fake, client):
    info_hash = "6" * 40
    fake.add_torrent(
        info_hash,
        "Album",
        files=[
            {"name": "Album/01 - Track.flac", "size": 10, "progress": 1.0, "priority": 1, "is_seed": True},
            {"name": "/absolute/evil.flac", "size": 20, "progress": 0.5, "priority": 0},
            {"name": "..\\..\\windows.mp3", "size": 30, "progress": 0.0, "priority": 0},
            {"name": "C:\\Music\\disc\\02.flac", "size": 40, "progress": 0.25, "priority": 1},
        ],
    )

    files = client.files(info_hash)

    assert [item.name for item in files] == [
        "Album/01 - Track.flac",
        "absolute/evil.flac",
        "windows.mp3",
        "Music/disc/02.flac",
    ]
    assert all(not Path(item.name).is_absolute() for item in files)
    assert all(".." not in Path(item.name).parts for item in files)
    assert files[0].size == 10
    assert files[0].progress == 1.0
    assert files[0].is_seed is True
    assert files[2].progress == 0.0


# ---------------------------------------------------------------------------
# Wait
# ---------------------------------------------------------------------------


def test_wait_polls_until_progress_reaches_complete(fake):
    instance = QBittorrentClient(config(fake))
    magnet = "magnet:?xt=urn:btih:" + "7" * 40 + "&dn=Album"
    try:
        handle = instance.add(TorrentSource.magnet(magnet, name="Album"))
        calls = {"count": 0}

        def sleep(_seconds: float) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                fake.set_state(handle.info_hash, "uploading", progress=1.0)

        instance._sleep = sleep
        result = instance.wait(
            handle.info_hash, timeout=5.0, poll_interval=0.01
        )
    finally:
        instance.close()

    assert isinstance(result, TorrentComplete)
    assert result.info_hash == handle.info_hash
    assert result.name == "Album"
    assert result.content_path == Path("/downloads/Album")
    assert result.save_path == Path("/downloads")
    assert [file.name for file in result.files] == ["Album/01 - Track.flac"]
    assert result.status is not None
    assert result.status.is_complete


def test_wait_returns_typed_failure_for_error_and_missing_files(fake):
    instance = QBittorrentClient(config(fake))
    try:
        error_hash = "8" * 40
        fake.add_torrent(error_hash, "Error", state="error")
        fake.set_state(error_hash, "error", error="permission denied")
        error = instance.wait(error_hash, timeout=1.0, poll_interval=0.01)

        missing_hash = "9" * 40
        fake.add_torrent(missing_hash, "Missing", state="missingFiles")
        fake.tracker_messages[missing_hash] = "data files missing"
        missing = instance.wait(missing_hash, timeout=1.0, poll_interval=0.01)
    finally:
        instance.close()

    assert isinstance(error, TorrentFailure)
    assert error.reason is TorrentFailureReason.ERROR
    assert error.error == "permission denied"
    assert "permission denied" in error.message
    assert error.state is TorrentState.ERROR

    assert isinstance(missing, TorrentFailure)
    assert missing.reason is TorrentFailureReason.MISSING_FILES
    assert missing.error == "data files missing"
    assert "data files missing" in missing.message
    assert missing.state is TorrentState.MISSING_FILES


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_wait_times_out(fake):
    clock = _FakeClock()
    instance = QBittorrentClient(
        config(fake), clock=clock, sleep=clock.advance
    )
    try:
        info_hash = "a" * 40
        fake.add_torrent(info_hash, "Slow", progress=0.0)
        result = instance.wait(
            info_hash, timeout=5.0, poll_interval=1.0
        )
    finally:
        instance.close()

    assert isinstance(result, TorrentFailure)
    assert result.reason is TorrentFailureReason.TIMEOUT
    assert result.state is TorrentState.DOWNLOADING
    assert "timed out" in result.message


def test_wait_can_fail_after_a_stall(fake):
    clock = _FakeClock()
    instance = QBittorrentClient(
        config(fake), clock=clock, sleep=clock.advance
    )
    try:
        info_hash = "b" * 40
        fake.add_torrent(info_hash, "Stalled", state="stalledDL", progress=0.0)
        result = instance.wait(
            info_hash, timeout=10.0, poll_interval=1.0, stall_timeout=3.0
        )
    finally:
        instance.close()

    assert isinstance(result, TorrentFailure)
    assert result.reason is TorrentFailureReason.STALLED
    assert result.state is TorrentState.STALLED
    assert "no progress" in result.message


# ---------------------------------------------------------------------------
# Cleanup, pause and resume
# ---------------------------------------------------------------------------


def test_remove_without_data_leaves_the_torrent_seeding(fake, client):
    info_hash = "c" * 40
    fake.add_torrent(info_hash, "Keep Data", progress=1.0, state="uploading")

    client.remove(info_hash, delete_files=False)

    assert info_hash in fake.torrents
    assert fake.torrents[info_hash]["state"] == "uploading"
    assert info_hash not in fake.deleted_data
    assert fake.files_on_disk[info_hash]
    assert not any(
        request["path"] == "/api/v2/torrents/delete"
        for request in fake.requests
    )


def test_remove_with_data_deletes_the_files(fake, client):
    info_hash = "d" * 40
    fake.add_torrent(info_hash, "Delete Data", progress=1.0, state="uploading")

    client.remove(info_hash, delete_files=True)

    assert info_hash not in fake.torrents
    assert info_hash in fake.deleted_data
    assert info_hash not in fake.files_on_disk


def test_remove_is_idempotent_for_a_missing_torrent(client):
    client.remove("e" * 40, delete_files=True)


def test_keep_torrents_leaves_the_torrent_seeding(fake, client):
    info_hash = "f" * 40
    fake.add_torrent(info_hash, "Seeding", progress=1.0, state="uploading")

    # --keep-torrents means the orchestrator simply does not call remove().
    status = client.status(info_hash)

    assert status is not None
    assert status.state is TorrentState.SEEDING
    assert info_hash in fake.torrents


def test_pause_and_resume_use_the_qbittorrent_4_endpoints(fake, client):
    info_hash = "0" * 40
    fake.add_torrent(info_hash, "Pause Me", progress=0.5)

    client.pause(info_hash)
    paused = client.status(info_hash)
    client.resume(info_hash)
    resumed = client.status(info_hash)

    assert paused is not None
    assert paused.state is TorrentState.STALLED
    assert paused.raw_state == "pausedDL"
    assert resumed is not None
    assert resumed.state is TorrentState.DOWNLOADING


def test_pause_and_resume_fall_back_to_qbittorrent_5_stop_start(fake):
    fake.legacy_actions = True
    instance = QBittorrentClient(config(fake))
    try:
        info_hash = "1" * 40
        fake.add_torrent(info_hash, "Pause Me", progress=0.5)
        instance.pause(info_hash)
        paused = instance.status(info_hash)
        instance.resume(info_hash)
        resumed = instance.status(info_hash)
    finally:
        instance.close()

    assert paused is not None
    assert paused.raw_state == "pausedDL"
    assert resumed is not None
    assert resumed.raw_state == "downloading"
    paths = [request["path"] for request in fake.requests]
    assert "/api/v2/torrents/stop" in paths
    assert "/api/v2/torrents/start" in paths


# ---------------------------------------------------------------------------
# Secrecy and protocol shape
# ---------------------------------------------------------------------------


def test_credentials_cookies_and_passkeys_never_appear_in_logs(fake, caplog):
    fake.torrent_payload = torrent_bytes("Private")
    url = f"{fake.url}/private/private.torrent?apikey={INDEXER_KEY}"
    instance = QBittorrentClient(config(fake))
    try:
        with caplog.at_level(logging.DEBUG):
            instance.status("a" * 40)
            instance.add(TorrentSource.torrent_url(url))
            fake.invalidate_sessions()
            instance.status("a" * 40)
            with pytest.raises(QBittorrentError):
                fake.torrent_payload = None
                instance.add(TorrentSource.torrent_url(url))
    finally:
        instance.close()

    assert caplog.records
    logged = caplog.text
    assert PASSWORD not in logged
    assert SESSION_TOKEN not in logged
    assert INDEXER_KEY not in logged
    assert "tracker-secret" not in logged


def test_the_client_satisfies_the_torrent_client_protocol(client):
    assert isinstance(client, TorrentClient)


def test_source_rejects_a_malformed_info_hash():
    with pytest.raises(ValueError):
        TorrentSource.magnet(
            "magnet:?xt=urn:btih:" + "a" * 40,
            info_hash="not-a-hash",
        )


def test_source_and_config_reprs_redact_url_credentials():
    private_url = f"http://example.invalid/album.torrent?apikey={INDEXER_KEY}"
    source = TorrentSource.torrent_url(private_url)
    assert INDEXER_KEY not in repr(source)
    assert "<redacted>" in repr(source)

    magnet = (
        "magnet:?xt=urn:btih:"
        + "a" * 40
        + "&tr=http://tracker.invalid/announce?passkey=tracker-secret"
    )
    assert "tracker-secret" not in repr(TorrentSource.magnet(magnet))

    configured = QBittorrentConfig(
        url="http://admin:hunter2@example.invalid/",
        username="admin",
        password="hunter2",
    )
    rendered = repr(configured)
    assert "hunter2" not in rendered
    assert INDEXER_KEY not in rendered

    with pytest.raises(ValueError):
        QBittorrentConfig(
            url=f"http://example.invalid/?token={INDEXER_KEY}",
            username="admin",
            password="hunter2",
        )
