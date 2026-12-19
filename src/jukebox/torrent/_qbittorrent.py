"""qBittorrent Web API v2 client.

The rest of the downloader talks to qBittorrent through the small
:class:`TorrentClient` protocol in this module: add a magnet or ``.torrent``,
poll its status, list its files, pause/resume it, wait for completion and
remove it.  ``QBittorrentClient`` is the only implementation today; keeping the
protocol separate means a Transmission backend (or a fake in tests) can be
dropped in without changing the orchestrator.

Security notes that are easy to lose when editing this file:

* credentials, the session cookie and indexer keys are registered with a
  module-level redactor and never put into log messages or exception strings;
* torrent download URLs are fetched by a *separate* HTTP client so the
  qBittorrent session cookie is never sent to an indexer;
* tracker URLs are never returned by :meth:`QBittorrentClient.status`; only
  tracker error messages are.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, Self, runtime_checkable
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import httpx

log = logging.getLogger(__name__)

LOGIN_PATH = "/api/v2/auth/login"
#: Hop limit when resolving an indexer download URL to bytes or a magnet.
_MAX_TORRENT_REDIRECTS = 5
_INFO_HASH_HEX_LENGTH = 40
_INFO_HASH_BASE32_LENGTH = 32
# A real .torrent nests only a handful of levels (dict -> list -> dict).  A
# hostile payload can otherwise exhaust Python's recursion limit inside the
# parser and escape as RecursionError instead of a clean "unreadable" result.
_MAX_BENCODE_DEPTH = 64
_INFINITE_ETA = 8_640_000
_MAGNET_QUERY_KEYS = {
    "apikey",
    "api_key",
    "auth",
    "key",
    "passkey",
    "pass",
    "password",
    "token",
}


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------

_SECRETS: set[str] = set()
_URL_PATTERN = re.compile(r"https?://[^\s\"'<>]+|magnet:\?[^\s\"'<>]+")
_SECRET_PAIR_PATTERN = re.compile(
    r"(?i)\b(passkey|apikey|api_key|token|password|secret|auth)"
    r"\s*[=:]\s*[^\s,;\"']+"
)
_COOKIE_PAIR_PATTERN = re.compile(r"(?i)\b((?:QBT_)?SID[^=;\s]*)=([^;\s\"']+)")
_BEARER_PATTERN = re.compile(r"(?i)\b(Bearer\s+)[^\s\"']+")


def _register_secret(value: str | None) -> None:
    """Remember a credential so a stray log line or exception is redacted."""
    if value and len(value) >= 4:
        _SECRETS.add(value)


def _redact_urls(text: str) -> str:
    """Replace the query string of every URL; it may carry an API key."""

    def replacement(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
        except ValueError:
            return "<redacted-url>"
        netloc = parts.netloc
        if "@" in netloc:
            # userinfo may be basic-auth credentials.
            netloc = "<redacted>@" + netloc.rsplit("@", 1)[1]
        if not parts.query and netloc == parts.netloc:
            return raw
        query = "<redacted>" if parts.query else parts.query
        return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))

    return _URL_PATTERN.sub(replacement, text)


def _redact(value: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        value = value.replace(secret, "<redacted>")
    value = _SECRET_PAIR_PATTERN.sub(
        lambda match: f"{match.group(1)}=<redacted>", value
    )
    value = _COOKIE_PAIR_PATTERN.sub(
        lambda match: f"{match.group(1)}=<redacted>", value
    )
    value = _BEARER_PATTERN.sub(
        lambda match: f"{match.group(1)}<redacted>", value
    )
    return _redact_urls(value)


class _RedactFilter(logging.Filter):
    """Redact secrets from httpx/httpcore records before they reach a handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._arg(value) for value in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: self._arg(value) for key, value in record.args.items()}
        return True

    @classmethod
    def _arg(cls, value: object) -> object:
        if isinstance(value, str):
            return _redact(value)
        if isinstance(value, bytes):
            return _redact(value.decode("utf-8", "replace")).encode()
        if isinstance(value, httpx.URL):
            return _redact(str(value))
        if isinstance(value, tuple):
            if (
                len(value) == 2
                and isinstance(value[0], bytes)
                and value[0].lower() in {b"set-cookie", b"cookie", b"authorization"}
            ):
                # Redact the value even before we have parsed the SID; the
                # response headers are logged by httpcore first.
                return value[0], b"<redacted>"
            return tuple(cls._arg(item) for item in value)
        if isinstance(value, list):
            return [cls._arg(item) for item in value]
        if isinstance(value, dict):
            return {key: cls._arg(item) for key, item in value.items()}
        return value


# httpcore logs on child loggers (httpcore.http11, ...), so a filter on the
# parent alone would miss the response headers that carry Set-Cookie.
for _logger_name in (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
):
    _library_logger = logging.getLogger(_logger_name)
    if not any(isinstance(item, _RedactFilter) for item in _library_logger.filters):
        _library_logger.addFilter(_RedactFilter())


# ---------------------------------------------------------------------------
# Public value objects
# ---------------------------------------------------------------------------


class TorrentState(StrEnum):
    """The states the rest of the application is allowed to see."""

    QUEUED = "queued"
    CHECKING = "checking"
    DOWNLOADING = "downloading"
    STALLED = "stalled"
    SEEDING = "seeding"
    COMPLETE = "complete"
    ERROR = "error"
    MISSING_FILES = "missing_files"


class TorrentFailureReason(StrEnum):
    ERROR = "error"
    MISSING_FILES = "missing_files"
    TIMEOUT = "timeout"
    STALLED = "stalled"


# qBittorrent 4.6 and 5.x names.  Include both spellings because the API
# changed ``paused*`` to ``stopped*`` in 5.0 while older installs remain common.
_STATE_MAP: dict[str, TorrentState] = {
    "error": TorrentState.ERROR,
    "missingFiles": TorrentState.MISSING_FILES,
    "allocating": TorrentState.QUEUED,
    "queuedDL": TorrentState.QUEUED,
    "queuedForChecking": TorrentState.QUEUED,
    "unknown": TorrentState.QUEUED,
    "checkingDL": TorrentState.CHECKING,
    "checkingUP": TorrentState.CHECKING,
    "checkingResumeData": TorrentState.CHECKING,
    "moving": TorrentState.CHECKING,
    "metaDL": TorrentState.DOWNLOADING,
    "forcedMetaDL": TorrentState.DOWNLOADING,
    "downloading": TorrentState.DOWNLOADING,
    "forcedDL": TorrentState.DOWNLOADING,
    "stalledDL": TorrentState.STALLED,
    "pausedDL": TorrentState.STALLED,
    "stoppedDL": TorrentState.STALLED,
    "uploading": TorrentState.SEEDING,
    "forcedUP": TorrentState.SEEDING,
    "stalledUP": TorrentState.SEEDING,
    "queuedUP": TorrentState.COMPLETE,
    "pausedUP": TorrentState.COMPLETE,
    "stoppedUP": TorrentState.COMPLETE,
}


def map_torrent_state(raw_state: str) -> TorrentState:
    """Map a qBittorrent state string to the internal state.

    Unknown values stay visible as ``raw_state`` on :class:`TorrentStatus` and
    are treated as queued: a state we do not understand should not be mistaken
    for a completed or failed download.
    """
    return _STATE_MAP.get(raw_state, TorrentState.QUEUED)


@dataclass(frozen=True, slots=True)
class TorrentStatus:
    info_hash: str
    name: str
    state: TorrentState
    raw_state: str
    progress: float
    bytes_done: int
    bytes_total: int
    download_speed: int
    eta_seconds: int | None
    seeds: int
    leechers: int
    peers: int
    swarm_seeds: int
    swarm_leechers: int
    save_path: Path
    content_path: Path
    error: str | None = None
    category: str | None = None
    added_on: int | None = None
    amount_left: int = 0

    @property
    def is_complete(self) -> bool:
        return self.progress >= 1.0 and self.state in (
            TorrentState.COMPLETE,
            TorrentState.SEEDING,
        )


@dataclass(frozen=True, slots=True)
class TorrentFile:
    """One file inside a torrent.

    ``name`` is always a relative POSIX path.  Absolute prefixes, Windows
    drive letters and ``.``/``..`` segments are removed so callers can join it
    under a download root without a traversal check of their own.
    """

    name: str
    size: int
    progress: float
    priority: int = 0
    is_seed: bool = False

    @property
    def path(self) -> Path:
        return Path(self.name)


class TorrentSourceKind(StrEnum):
    MAGNET = "magnet"
    URL = "url"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class TorrentSource:
    """What to hand to qBittorrent.

    ``download`` only matters for ``URL`` sources.  ``None`` means "decide
    from the URL": URLs carrying an API key, token, passkey or userinfo are
    fetched locally and uploaded, because qBittorrent may not be able to
    authenticate to a private indexer from its own host.
    """

    kind: TorrentSourceKind
    value: str | bytes
    name: str | None = None
    info_hash: str | None = None
    download: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TorrentSourceKind):
            try:
                object.__setattr__(self, "kind", TorrentSourceKind(self.kind))
            except ValueError:
                raise ValueError(f"unknown torrent source kind: {self.kind!r}") from None
        if self.kind is TorrentSourceKind.FILE:
            if not isinstance(self.value, (bytes, bytearray)) or not self.value:
                raise ValueError("a torrent file source needs non-empty bytes")
        elif not isinstance(self.value, str) or not self.value:
            raise ValueError(f"a {self.kind.value} source needs a non-empty string")
        if self.info_hash is not None:
            normalized = normalize_info_hash(self.info_hash)
            if normalized is None:
                raise ValueError("info_hash must be a 40-character hex or 32-character base32 hash")
            object.__setattr__(self, "info_hash", normalized)

    @classmethod
    def magnet(
        cls, uri: str, *, name: str | None = None, info_hash: str | None = None
    ) -> Self:
        return cls(TorrentSourceKind.MAGNET, uri, name=name, info_hash=info_hash)

    @classmethod
    def torrent_url(
        cls,
        url: str,
        *,
        name: str | None = None,
        info_hash: str | None = None,
        download: bool | None = None,
    ) -> Self:
        return cls(
            TorrentSourceKind.URL,
            url,
            name=name,
            info_hash=info_hash,
            download=download,
        )

    @classmethod
    def torrent_file(
        cls, data: bytes, *, name: str | None = None, info_hash: str | None = None
    ) -> Self:
        return cls(TorrentSourceKind.FILE, bytes(data), name=name, info_hash=info_hash)

    def __repr__(self) -> str:
        # A magnet or private-indexer URL can carry a tracker passkey or API
        # key; never let a debugger/log line print it.
        if self.kind is TorrentSourceKind.FILE:
            value = f"<{len(self.value)} bytes>"
        else:
            value = _redact_urls(str(self.value))
        return (
            f"TorrentSource(kind={self.kind.value!r}, value={value!r},"
            f" name={self.name!r}, info_hash={self.info_hash!r},"
            f" download={self.download!r})"
        )


@dataclass(frozen=True, slots=True)
class _TorrentPayload:
    """What an indexer download URL resolved to: a file or a magnet."""

    data: bytes | None = None
    magnet: str | None = None
    info_hash: str | None = None


@dataclass(frozen=True, slots=True)
class TorrentHandle:
    info_hash: str
    name: str | None = None
    save_path: Path | None = None
    category: str | None = None
    source: TorrentSourceKind | None = None


@dataclass(frozen=True, slots=True)
class TorrentComplete:
    info_hash: str
    content_path: Path
    save_path: Path
    name: str
    files: tuple[TorrentFile, ...] = ()
    status: TorrentStatus | None = None


@dataclass(frozen=True, slots=True)
class TorrentFailure:
    info_hash: str
    reason: TorrentFailureReason
    message: str
    state: TorrentState | None = None
    error: str | None = None

    def __str__(self) -> str:
        return self.message


type TorrentOutcome = TorrentComplete | TorrentFailure


@runtime_checkable
class TorrentClient(Protocol):
    """The contract the acquisition runner and importer code against."""

    def add(
        self,
        source: TorrentSource | str | bytes,
        *,
        save_path: str | Path | None = None,
        category: str | None = None,
        paused: bool = False,
        sequential_download: bool = False,
        first_last_piece_prio: bool = False,
    ) -> TorrentHandle: ...

    def status(self, info_hash: str) -> TorrentStatus | None: ...

    def files(self, info_hash: str) -> list[TorrentFile]: ...

    def remove(self, info_hash: str, *, delete_files: bool = False) -> None: ...

    def pause(self, info_hash: str) -> None: ...

    def resume(self, info_hash: str) -> None: ...

    def wait(
        self,
        info_hash: str,
        *,
        timeout: float | None = None,
        poll_interval: float | None = None,
        stall_timeout: float | None = None,
    ) -> TorrentOutcome: ...


# ---------------------------------------------------------------------------
# Info-hash derivation
# ---------------------------------------------------------------------------


class _BencodeError(ValueError):
    pass


def _parse_bencode(
    data: bytes, index: int = 0, depth: int = 0
) -> tuple[object, int]:
    if depth > _MAX_BENCODE_DEPTH:
        raise _BencodeError("bencode nesting is too deep")
    if index >= len(data):
        raise _BencodeError("unexpected end of bencoded data")
    token = data[index : index + 1]
    if token == b"i":
        end = data.find(b"e", index + 1)
        if end < 0:
            raise _BencodeError("unterminated integer")
        try:
            return int(data[index + 1 : end]), end + 1
        except ValueError as error:
            raise _BencodeError("invalid integer") from error
    if token == b"l":
        values: list[object] = []
        index += 1
        while True:
            if index >= len(data):
                raise _BencodeError("unterminated list")
            if data[index : index + 1] == b"e":
                return values, index + 1
            value, index = _parse_bencode(data, index, depth + 1)
            values.append(value)
    if token == b"d":
        values: dict[bytes, object] = {}
        index += 1
        while True:
            if index >= len(data):
                raise _BencodeError("unterminated dictionary")
            if data[index : index + 1] == b"e":
                return values, index + 1
            key, index = _parse_bencode(data, index, depth + 1)
            if not isinstance(key, bytes):
                raise _BencodeError("dictionary key is not a byte string")
            value, index = _parse_bencode(data, index, depth + 1)
            values[key] = value
    if token.isdigit():
        colon = data.find(b":", index)
        if colon < 0:
            raise _BencodeError("unterminated byte string")
        try:
            length = int(data[index:colon])
        except ValueError as error:
            raise _BencodeError("invalid byte string length") from error
        start = colon + 1
        end = start + length
        if length < 0 or end > len(data):
            raise _BencodeError("truncated byte string")
        return data[start:end], end
    raise _BencodeError("unknown bencode token")


def _info_span(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(b"d"):
        return None
    index = 1
    span: tuple[int, int] | None = None
    while index < len(data):
        if data[index : index + 1] == b"e":
            return span
        key, index = _parse_bencode(data, index, 1)
        if not isinstance(key, bytes):
            return None
        start = index
        _, index = _parse_bencode(data, index, 1)
        if key == b"info":
            span = (start, index)
    return None


def _torrent_name(data: bytes) -> str | None:
    try:
        payload, _ = _parse_bencode(data)
    except (_BencodeError, RecursionError):
        # RecursionError is defense in depth: _parse_bencode bounds nesting
        # itself, but an unreadable payload must never escape this helper.
        return None
    if not isinstance(payload, dict):
        return None
    info = payload.get(b"info")
    if not isinstance(info, dict):
        return None
    for key in (b"name.utf-8", b"name"):
        value = info.get(key)
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
    return None


def _normalize_btih(value: str) -> str | None:
    value = value.strip()
    if len(value) == _INFO_HASH_HEX_LENGTH:
        if not re.fullmatch(r"[0-9a-fA-F]{40}", value):
            return None
        return value.lower()
    if len(value) == _INFO_HASH_BASE32_LENGTH:
        if not re.fullmatch(r"[A-Za-z2-7]{32}", value):
            return None
        try:
            decoded = base64.b32decode(value.upper(), casefold=True)
        except (binascii.Error, ValueError):
            return None
        if len(decoded) == 20:
            return decoded.hex()
    return None


def normalize_info_hash(value: str) -> str | None:
    """Normalize a v1 BitTorrent info hash to lowercase hex."""
    return _normalize_btih(value)


def info_hash_from_magnet(uri: str) -> str | None:
    """Extract the v1 ``xt=urn:btih:`` hash from a magnet URI."""
    if not uri.lower().startswith("magnet:?"):
        return None
    try:
        query = urlsplit(uri).query
    except ValueError:
        return None
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key.lower() != "xt":
            continue
        if value.lower().startswith("urn:btih:"):
            return _normalize_btih(value[len("urn:btih:") :])
    return None


def info_hash_from_torrent(data: bytes) -> str | None:
    """SHA-1 of the bencoded ``info`` dictionary, or ``None`` if unreadable."""
    try:
        span = _info_span(data)
    except (_BencodeError, RecursionError):
        # RecursionError is defense in depth: _parse_bencode bounds nesting
        # itself, but unreadable data must always yield None, not an exception.
        return None
    if span is None:
        return None
    start, end = span
    return hashlib.sha1(data[start:end]).hexdigest()


# ---------------------------------------------------------------------------
# Configuration and errors
# ---------------------------------------------------------------------------


class QBittorrentError(RuntimeError):
    """Base error; its message never contains credentials or URL queries."""


class AuthenticationError(QBittorrentError):
    """qBittorrent rejected the credentials or an expired session."""


@dataclass(frozen=True, slots=True)
class QBittorrentConfig:
    url: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    api_key: str | None = field(default=None, repr=False)
    category: str | None = None
    save_path: str | None = None
    timeout: float = 30.0
    poll_interval: float = 2.0
    completion_timeout: float = 3600.0
    stall_timeout: float | None = None

    def __post_init__(self) -> None:
        url = str(self.url).strip().rstrip("/")
        if not url:
            raise ValueError("QBITTORRENT_URL is not set")
        try:
            parsed = urlsplit(url)
            parsed.port  # force validation of a malformed port
        except ValueError:
            raise ValueError("QBITTORRENT_URL is not a valid URL") from None
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("QBITTORRENT_URL must be an http(s) URL")
        if parsed.query or parsed.fragment:
            raise ValueError("QBITTORRENT_URL must not include a query or fragment")
        object.__setattr__(self, "url", url)
        if self.api_key is not None:
            api_key = self.api_key.strip()
            object.__setattr__(self, "api_key", api_key or None)
        if self.api_key is None and (self.username is None or self.password is None):
            raise ValueError(
                "qBittorrent needs QBITTORRENT_USERNAME and QBITTORRENT_PASSWORD,"
                " or QBITTORRENT_API_KEY"
            )
        if self.save_path is not None:
            object.__setattr__(self, "save_path", str(self.save_path))
        if self.category is not None:
            object.__setattr__(self, "category", str(self.category))
        if self.timeout <= 0:
            raise ValueError("qBittorrent request timeout must be positive")
        if self.poll_interval < 0:
            raise ValueError("qBittorrent poll interval cannot be negative")
        if self.completion_timeout <= 0:
            raise ValueError("qBittorrent completion timeout must be positive")
        if self.stall_timeout is not None and self.stall_timeout <= 0:
            raise ValueError("qBittorrent stall timeout must be positive")

    @property
    def origin(self) -> str:
        parsed = urlsplit(self.url)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme}://{host}{port}"

    def __repr__(self) -> str:
        # The dataclass already hides password/api_key; redact the URL too in
        # case a reverse-proxy URL embeds credentials or a token query.
        return (
            f"QBittorrentConfig(url={_redact_urls(self.url)!r},"
            f" username={self.username!r}, password=<redacted>,"
            f" api_key=<redacted>, category={self.category!r},"
            f" save_path={self.save_path!r}, timeout={self.timeout!r},"
            f" poll_interval={self.poll_interval!r},"
            f" completion_timeout={self.completion_timeout!r},"
            f" stall_timeout={self.stall_timeout!r})"
        )

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None
    ) -> "QBittorrentConfig":
        env = os.environ if environ is None else environ

        def value(name: str) -> str | None:
            raw = env.get(name)
            return raw if raw else None

        def number(name: str, default: float) -> float:
            raw = value(name)
            if raw is None:
                return default
            try:
                return float(raw)
            except ValueError as error:
                raise ValueError(f"{name} must be a number") from error

        url = value("QBITTORRENT_URL")
        if url is None:
            raise ValueError("QBITTORRENT_URL is not set")
        stall = value("QBITTORRENT_STALL_TIMEOUT")
        return cls(
            url=url,
            username=value("QBITTORRENT_USERNAME"),
            password=value("QBITTORRENT_PASSWORD"),
            api_key=value("QBITTORRENT_API_KEY"),
            category=value("QBITTORRENT_CATEGORY"),
            save_path=value("QBITTORRENT_SAVE_PATH"),
            timeout=number("QBITTORRENT_TIMEOUT", 30.0),
            poll_interval=number("QBITTORRENT_POLL_INTERVAL", 2.0),
            completion_timeout=number("QBITTORRENT_COMPLETION_TIMEOUT", 3600.0),
            stall_timeout=None if stall is None else float(stall),
        )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class QBittorrentClient:
    def __init__(
        self,
        config: QBittorrentConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        download_transport: httpx.BaseTransport | None = None,
        sleep=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self._config = config
        self._sleep = sleep
        self._clock = clock
        self._authenticated = config.api_key is not None
        # Parallel workers can all discover an expired session at once; one
        # login is enough, the rest should reuse the cookie.
        self._auth_lock = threading.RLock()
        self._known_categories: set[str] = set()
        _register_secret(config.password)
        _register_secret(config.api_key)

        headers = {
            "User-Agent": "jukebox/0.3 (+torrent)",
            "Referer": config.origin,
            "Origin": config.origin,
        }
        if config.api_key is not None:
            headers["Authorization"] = f"Bearer {config.api_key}"
        self._http = httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(config.timeout),
            follow_redirects=True,
            transport=transport,
        )
        # Deliberately a different client: the SID cookie and Authorization
        # header must never travel to an indexer.
        self._download_http = httpx.Client(
            headers={"User-Agent": "jukebox/0.3 (+torrent)"},
            timeout=httpx.Timeout(config.timeout),
            follow_redirects=True,
            transport=download_transport,
        )

    # -- lifecycle -------------------------------------------------------
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()
        self._download_http.close()

    def version(self) -> str:
        """Return the qBittorrent application version, logging in if needed.

        The CLI calls this once at startup: it proves the URL is reachable and
        the credentials are accepted before any metadata URL is fetched.
        """

        response = self._request("GET", "/api/v2/app/version")
        return response.text.strip()

    @property
    def origin(self) -> str:
        """The base URL without userinfo or a query string, safe to print."""

        return self._config.origin

    def preferences(self) -> dict[str, object]:
        """Return qBittorrent's application preferences.

        Only the keys the doctor needs are consumed by callers; the raw
        payload may contain proxy credentials, so it is never logged or
        interpolated into an error message.
        """

        response = self._request("GET", "/api/v2/app/preferences")
        payload = _json(response)
        if not isinstance(payload, dict):
            raise QBittorrentError(
                "qBittorrent returned invalid application preferences"
            )
        return payload

    def transfer_info(self) -> dict[str, object]:
        """Return the global transfer state (connection status and rates)."""

        response = self._request("GET", "/api/v2/transfer/info")
        payload = _json(response)
        if not isinstance(payload, dict):
            raise QBittorrentError("qBittorrent returned invalid transfer info")
        return payload

    # -- protocol --------------------------------------------------------
    def add(
        self,
        source: TorrentSource | str | bytes,
        *,
        save_path: str | Path | None = None,
        category: str | None = None,
        paused: bool = False,
        sequential_download: bool = False,
        first_last_piece_prio: bool = False,
    ) -> TorrentHandle:
        source = _coerce_source(source)
        save = str(save_path) if save_path is not None else self._config.save_path
        chosen_category = category if category is not None else self._config.category
        if chosen_category:
            self._ensure_category(chosen_category, save)

        info_hash = source.info_hash
        name = source.name
        started_at = int(time.time()) - 10

        if source.kind is TorrentSourceKind.MAGNET:
            info_hash = info_hash or info_hash_from_magnet(source.value)
            self._add_or_adopt(
                info_hash,
                urls=source.value,
                save_path=save,
                category=chosen_category,
                paused=paused,
                sequential_download=sequential_download,
                first_last_piece_prio=first_last_piece_prio,
            )
            if info_hash is None:
                info_hash, name = self._resolve_added(name, started_at)

        elif source.kind is TorrentSourceKind.URL:
            download = source.download
            if download is None:
                download = _looks_private(source.value)
            if download:
                payload = self._download_torrent(source.value)
                if payload.magnet:
                    # Prowlarr answers a magnet-only release (Knaben and other
                    # meta-search indexers) with a redirect to ``magnet:``.
                    # That is a usable source, not a failed download.
                    info_hash = info_hash or payload.info_hash
                    self._add_or_adopt(
                        info_hash,
                        urls=payload.magnet,
                        save_path=save,
                        category=chosen_category,
                        paused=paused,
                        sequential_download=sequential_download,
                        first_last_piece_prio=first_last_piece_prio,
                    )
                else:
                    data = payload.data or b""
                    info_hash = info_hash or info_hash_from_torrent(data)
                    name = name or _torrent_name(data)
                    self._add_or_adopt(
                        info_hash,
                        torrent=(_torrent_filename(name), data),
                        save_path=save,
                        category=chosen_category,
                        paused=paused,
                        sequential_download=sequential_download,
                        first_last_piece_prio=first_last_piece_prio,
                    )
            else:
                self._add_or_adopt(
                    info_hash,
                    urls=source.value,
                    save_path=save,
                    category=chosen_category,
                    paused=paused,
                    sequential_download=sequential_download,
                    first_last_piece_prio=first_last_piece_prio,
                )
            if info_hash is None:
                info_hash, name = self._resolve_added(name, started_at)

        else:
            data = bytes(source.value)
            info_hash = info_hash or info_hash_from_torrent(data)
            name = name or _torrent_name(data)
            if info_hash is None:
                raise QBittorrentError("could not derive an info hash from the torrent file")
            self._add_or_adopt(
                info_hash,
                torrent=(_torrent_filename(name), data),
                save_path=save,
                category=chosen_category,
                paused=paused,
                sequential_download=sequential_download,
                first_last_piece_prio=first_last_piece_prio,
            )

        if info_hash is None:
            raise QBittorrentError(
                "qBittorrent accepted the torrent but its info hash could not be determined"
            )
        if name is None:
            status = self.status(info_hash)
            if status is not None:
                name = status.name
        return TorrentHandle(
            info_hash=info_hash,
            name=name,
            save_path=Path(save) if save else None,
            category=chosen_category,
            source=source.kind,
        )

    def status(self, info_hash: str) -> TorrentStatus | None:
        normalized = _require_hash(info_hash)
        response = self._request(
            "GET",
            "/api/v2/torrents/info",
            params={"hashes": normalized},
            allow_status={404},
        )
        if response.status_code == 404:
            return None
        payloads = _json(response)
        if not isinstance(payloads, list):
            raise QBittorrentError("qBittorrent returned an invalid torrent list")
        payload = next(
            (
                item
                for item in payloads
                if isinstance(item, dict)
                and str(item.get("hash", "")).lower() == normalized
            ),
            None,
        )
        if payload is None:
            return None
        state = map_torrent_state(str(payload.get("state") or "unknown"))
        error = payload.get("error") or payload.get("error_string")
        if state in (TorrentState.ERROR, TorrentState.MISSING_FILES) and not error:
            error = self._tracker_error(normalized)
        return _status_from_payload(payload, error=error)

    def files(self, info_hash: str) -> list[TorrentFile]:
        normalized = _require_hash(info_hash)
        response = self._request(
            "GET",
            "/api/v2/torrents/files",
            params={"hash": normalized},
            allow_status={404},
        )
        if response.status_code == 404:
            return []
        payloads = _json(response)
        if not isinstance(payloads, list):
            raise QBittorrentError("qBittorrent returned an invalid file list")
        return [
            TorrentFile(
                name=_safe_relative_name(str(item.get("name") or "")),
                size=_int(item.get("size")),
                progress=_progress(item.get("progress")),
                priority=_int(item.get("priority")),
                is_seed=bool(item.get("is_seed")),
            )
            for item in payloads
            if isinstance(item, dict)
        ]

    def set_file_priorities(
        self, info_hash: str, priorities: Mapping[int, int]
    ) -> None:
        """Download only the files whose priority is non-zero.

        qBittorrent accepts a pipe-separated list of file indexes per
        priority.  Priority 0 marks a file as do-not-download; 1 is normal.
        """

        normalized = _require_hash(info_hash)
        grouped: dict[int, list[int]] = {}
        for index, priority in priorities.items():
            grouped.setdefault(int(priority), []).append(int(index))
        for priority, indexes in grouped.items():
            self._request(
                "POST",
                "/api/v2/torrents/filePrio",
                data={
                    "hash": normalized,
                    "id": "|".join(str(index) for index in sorted(indexes)),
                    "priority": str(priority),
                },
            )

    def remove(self, info_hash: str, *, delete_files: bool = False) -> None:
        """Remove the torrent, or leave it seeding when ``delete_files`` is false.

        qBittorrent's delete endpoint always drops the torrent from the session,
        which stops seeding even when ``deleteFiles=false``.  The ticket's
        ``--keep-torrents`` mode therefore leaves a completed torrent untouched:
        ``delete_files=False`` is a no-op, while ``delete_files=True`` removes
        both the torrent and its payload.
        """
        normalized = _require_hash(info_hash)
        if not delete_files:
            return
        response = self._request(
            "POST",
            "/api/v2/torrents/delete",
            data={
                "hashes": normalized,
                "deleteFiles": "true",
            },
            allow_status={404},
        )
        if response.status_code == 404:
            # Already gone; cleanup is deliberately idempotent.
            return

    def pause(self, info_hash: str) -> None:
        self._torrent_action(info_hash, primary="pause", fallback="stop", verb="pause")

    def resume(self, info_hash: str) -> None:
        self._torrent_action(info_hash, primary="resume", fallback="start", verb="resume")

    def wait(
        self,
        info_hash: str,
        *,
        timeout: float | None = None,
        poll_interval: float | None = None,
        stall_timeout: float | None = None,
    ) -> TorrentOutcome:
        normalized = _require_hash(info_hash)
        limit = self._config.completion_timeout if timeout is None else timeout
        interval = self._config.poll_interval if poll_interval is None else poll_interval
        stall = self._config.stall_timeout if stall_timeout is None else stall_timeout
        started = self._clock()
        deadline = started + limit
        last_progress = -1.0
        last_change = started
        status: TorrentStatus | None = None

        while True:
            status = self.status(normalized)
            now = self._clock()

            if status is not None:
                if status.state is TorrentState.ERROR:
                    error = status.error or "qBittorrent reported an error"
                    return TorrentFailure(
                        info_hash=normalized,
                        reason=TorrentFailureReason.ERROR,
                        message=f"torrent failed: {error}",
                        state=status.state,
                        error=status.error,
                    )
                if status.state is TorrentState.MISSING_FILES:
                    error = status.error or "torrent data files are missing"
                    return TorrentFailure(
                        info_hash=normalized,
                        reason=TorrentFailureReason.MISSING_FILES,
                        message=f"torrent failed: {error}",
                        state=status.state,
                        error=status.error,
                    )
                if status.is_complete:
                    return TorrentComplete(
                        info_hash=normalized,
                        content_path=status.content_path,
                        save_path=status.save_path,
                        name=status.name,
                        files=tuple(self.files(normalized)),
                        status=status,
                    )
                if status.progress > last_progress:
                    last_progress = status.progress
                    last_change = now
                if (
                    stall is not None
                    and stall > 0
                    and status.state
                    in (TorrentState.DOWNLOADING, TorrentState.STALLED)
                    and now - last_change >= stall
                ):
                    return TorrentFailure(
                        info_hash=normalized,
                        reason=TorrentFailureReason.STALLED,
                        message=(
                            f"torrent made no progress for {stall:g} seconds"
                            f" (state {status.raw_state})"
                        ),
                        state=status.state,
                        error=status.error,
                    )

            if now >= deadline:
                state = status.state if status is not None else None
                return TorrentFailure(
                    info_hash=normalized,
                    reason=TorrentFailureReason.TIMEOUT,
                    message=f"timed out after {limit:g} seconds waiting for torrent completion",
                    state=state,
                )
            self._sleep(interval)

    # -- HTTP ------------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
        allow_status: set[int] | None = None,
        retry_auth: bool = True,
    ) -> httpx.Response:
        allowed = allow_status or set()
        if not self._authenticated:
            self._login()
        url = f"{self._config.url}{path}"
        try:
            response = self._http.request(
                method, url, params=params, data=data, files=files
            )
        except httpx.HTTPError as error:
            raise QBittorrentError(
                f"qBittorrent request {method} {path} failed: {type(error).__name__}"
            ) from None

        if response.status_code in (401, 403) and path != LOGIN_PATH:
            if self._config.api_key is not None:
                raise AuthenticationError("qBittorrent rejected the configured API key")
            if retry_auth and self._config.username is not None:
                # Expired session: authenticate again and repeat the request.
                self._authenticated = False
                self._login()
                return self._request(
                    method,
                    path,
                    params=params,
                    data=data,
                    files=files,
                    allow_status=allowed,
                    retry_auth=False,
                )
            raise AuthenticationError(
                "qBittorrent refused the request: the session is not authorized"
            )
        if response.status_code >= 400 and response.status_code not in allowed:
            raise QBittorrentError(
                f"qBittorrent {method} {path} returned HTTP {response.status_code}"
            )
        return response

    def _login(self) -> None:
        with self._auth_lock:
            self._login_locked()

    def _login_locked(self) -> None:
        if self._authenticated:
            return
        if self._config.api_key is not None:
            self._authenticated = True
            return
        if self._config.username is None or self._config.password is None:
            raise AuthenticationError("qBittorrent credentials are not configured")
        try:
            response = self._http.post(
                f"{self._config.url}{LOGIN_PATH}",
                data={
                    "username": self._config.username,
                    "password": self._config.password,
                },
            )
        except httpx.HTTPError as error:
            raise AuthenticationError(
                f"could not reach qBittorrent to log in: {type(error).__name__}"
            ) from None
        if response.status_code == 403:
            raise AuthenticationError(
                "qBittorrent refused the login: the client IP may be banned"
                " after too many failed attempts"
            )
        if response.status_code == 401:
            raise AuthenticationError("qBittorrent rejected the configured credentials")
        if response.status_code >= 400:
            raise QBittorrentError(
                f"qBittorrent login returned HTTP {response.status_code}"
            )
        body = response.text.strip()
        if body.lower().startswith("fails"):
            raise AuthenticationError("qBittorrent rejected the configured credentials")
        self._authenticated = True
        for _, cookie in self._http.cookies.items():
            _register_secret(cookie)

    # -- add helpers -----------------------------------------------------
    def _add_or_adopt(self, info_hash: str | None, **kwargs: Any) -> None:
        response = self._add_request(**kwargs)
        if response.status_code != 409:
            return
        # The torrent is already in the session.  Adopting it keeps the run
        # working (resume, or a torrent another client added) instead of
        # failing the candidate and falling back to a worse release.
        if info_hash is not None and self.status(info_hash) is not None:
            return
        raise QBittorrentError(
            "qBittorrent rejected the add-torrent request:"
            " already in the session"
        )

    def _add_request(
        self,
        *,
        urls: str | None = None,
        torrent: tuple[str, bytes] | None = None,
        save_path: str | None,
        category: str | None,
        paused: bool,
        sequential_download: bool,
        first_last_piece_prio: bool,
    ) -> httpx.Response:
        form: dict[str, str] = {
            "paused": _bool(paused),
            "sequentialDownload": _bool(sequential_download),
            "firstLastPiecePrio": _bool(first_last_piece_prio),
            # Without this, automatic torrent management may override the
            # save path/category we just selected for this acquisition.
            "autoTMM": "false",
        }
        if save_path:
            form["savepath"] = save_path
        if category:
            form["category"] = category
        files = None
        if urls is not None:
            form["urls"] = urls
        elif torrent is not None:
            filename, payload = torrent
            files = {"torrents": (filename, payload, "application/x-bittorrent")}
        else:
            raise ValueError("add needs either a URL/magnet or torrent bytes")
        response = self._request(
            "POST",
            "/api/v2/torrents/add",
            data=form,
            files=files,
            allow_status={409},
        )
        if response.status_code == 409:
            # Already in the session (another client, a previous run, or the
            # same magnet added twice).  The caller decides whether that is
            # an adoption or a failure.
            return response
        # qBittorrent 4.x answers a plain "Ok."; 5.x answers JSON such as
        # {"added_torrent_ids": [...], "success_count": 1, "failure_count": 0}.
        # Treating that JSON as a rejection made a successful add look failed,
        # and the retry then hit 409 "already in the session".
        body = response.text.strip()
        if body and body.lower() not in {"ok.", "ok"}:
            try:
                answer = response.json()
            except ValueError:
                answer = None
            if not isinstance(answer, dict):
                raise QBittorrentError(
                    "qBittorrent rejected the add-torrent request"
                )
            if _int(answer.get("failure_count")) or not (
                _int(answer.get("success_count")) or answer.get("added_torrent_ids")
            ):
                raise QBittorrentError(
                    "qBittorrent rejected the add-torrent request"
                )
        return response

    def _ensure_category(self, category: str, save_path: str | None) -> None:
        if category in self._known_categories:
            return
        try:
            response = self._request("GET", "/api/v2/torrents/categories")
            payload = _json(response)
            if isinstance(payload, dict):
                self._known_categories.update(str(key) for key in payload)
                if category in payload:
                    return
        except QBittorrentError:
            # Older builds or a transient failure: try to create it and let
            # the 409 verification below give the real answer.
            pass

        response = self._request(
            "POST",
            "/api/v2/torrents/createCategory",
            data={
                "category": category,
                "savePath": save_path or "",
            },
            allow_status={409},
        )
        if response.status_code == 409:
            # qBittorrent uses 409 for an invalid name, but some versions also
            # return it when the category already exists. Re-read and decide.
            check = _json(self._request("GET", "/api/v2/torrents/categories"))
            if not isinstance(check, dict) or category not in check:
                raise QBittorrentError(
                    f"qBittorrent could not create category {category!r}"
                )
        self._known_categories.add(category)

    def _download_torrent(self, url: str) -> _TorrentPayload:
        """Fetch a release URL, following redirects to either bytes or magnet.

        Prowlarr serves its own ``/download`` endpoint even for releases that
        only carry a magnet.  For those it answers with a redirect to a
        ``magnet:`` URI, which httpx cannot follow (unsupported protocol), so
        redirects are walked by hand and a magnet is returned as a source.
        """

        current = url
        for _ in range(_MAX_TORRENT_REDIRECTS):
            try:
                response = self._download_http.get(
                    current, follow_redirects=False
                )
            except httpx.HTTPError as error:
                raise QBittorrentError(
                    "could not download the .torrent payload:"
                    f" {type(error).__name__}"
                ) from None
            if response.is_redirect:
                location = response.headers.get("location", "")
                if location.lower().startswith("magnet:"):
                    return _TorrentPayload(
                        magnet=location,
                        info_hash=info_hash_from_magnet(location),
                    )
                if not location:
                    raise QBittorrentError(
                        "could not download the .torrent payload:"
                        " redirect without a Location header"
                    )
                current = urljoin(current, location)
                continue
            if response.status_code >= 400:
                raise QBittorrentError(
                    "could not download the .torrent payload:"
                    f" HTTP {response.status_code}"
                )
            data = response.content
            if not data:
                raise QBittorrentError("the .torrent download was empty")
            if not data.startswith(b"d"):
                raise QBittorrentError("the .torrent download is not bencoded")
            return _TorrentPayload(data=data)
        raise QBittorrentError(
            "could not download the .torrent payload: too many redirects"
        )

    def _resolve_added(
        self, name: str | None, started_at: int
    ) -> tuple[str, str | None]:
        """Find a torrent qBittorrent accepted without us knowing its hash."""
        interval = self._config.poll_interval
        deadline = self._clock() + min(max(2.0, interval * 5), 30.0)
        wanted = _fold_name(name)
        while True:
            response = self._request("GET", "/api/v2/torrents/info")
            payloads = _json(response)
            if isinstance(payloads, list):
                candidates = [
                    item
                    for item in payloads
                    if isinstance(item, dict)
                    and _int(item.get("added_on")) >= started_at
                ]
                chosen = _choose_new_torrent(candidates, wanted, name)
                if chosen is not None:
                    info_hash = str(chosen.get("hash") or "").lower()
                    if info_hash:
                        return info_hash, str(chosen.get("name") or name or "") or None
            if self._clock() >= deadline:
                break
            self._sleep(interval)
        raise QBittorrentError(
            "qBittorrent accepted the torrent but its info hash could not be determined"
        )

    def _tracker_error(self, info_hash: str) -> str | None:
        try:
            response = self._request(
                "GET",
                "/api/v2/torrents/trackers",
                params={"hash": info_hash},
                allow_status={404},
            )
            if response.status_code == 404:
                return None
            payloads = _json(response)
        except QBittorrentError:
            return None
        if not isinstance(payloads, list):
            return None
        messages: list[str] = []
        for tracker in payloads:
            if not isinstance(tracker, dict):
                continue
            if tracker.get("status") not in (None, 4):
                # status 2 is "working"; its msg is not an error.
                continue
            message = tracker.get("msg") or tracker.get("message")
            if isinstance(message, str) and message.strip():
                cleaned = _redact(message.strip())
                if cleaned not in messages:
                    messages.append(cleaned)
        return "; ".join(messages) or None

    def _torrent_action(
        self, info_hash: str, *, primary: str, fallback: str, verb: str
    ) -> None:
        normalized = _require_hash(info_hash)
        response = self._request(
            "POST",
            f"/api/v2/torrents/{primary}",
            data={"hashes": normalized},
            allow_status={404, 405},
        )
        if response.status_code in (404, 405):
            # qBittorrent 5.0 renamed pause/resume to stop/start.
            response = self._request(
                "POST",
                f"/api/v2/torrents/{fallback}",
                data={"hashes": normalized},
                allow_status={404, 405},
            )
            if response.status_code in (404, 405):
                raise QBittorrentError(
                    f"qBittorrent does not support the {verb} action"
                )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _status_from_payload(payload: Mapping[str, object], *, error: object) -> TorrentStatus:
    raw_state = str(payload.get("state") or "unknown")
    state = map_torrent_state(raw_state)
    error_text = _redact(str(error)) if error else None
    if error_text is None:
        if state is TorrentState.ERROR:
            error_text = _redact(f"qBittorrent state: {raw_state}")
        elif state is TorrentState.MISSING_FILES:
            error_text = "qBittorrent reports missing files"
    size = _int(payload.get("size")) or _int(payload.get("total_size"))
    amount_left = _int(payload.get("amount_left"))
    progress = _progress(payload.get("progress"))
    if "completed" in payload:
        done = _int(payload.get("completed"))
    elif size:
        done = max(0, size - amount_left)
    else:
        done = int(progress * size)
    if progress >= 1.0:
        done = max(done, size)
    name = str(payload.get("name") or "")
    save_path = Path(str(payload.get("save_path") or ""))
    content_raw = payload.get("content_path")
    content_path = Path(str(content_raw)) if content_raw else save_path / name
    seeds = _count(payload.get("num_seeds"))
    leechers = _count(payload.get("num_leechs"))
    eta = _optional_int(payload.get("eta"))
    if eta is not None and (eta <= 0 or eta >= _INFINITE_ETA):
        eta = None
    return TorrentStatus(
        info_hash=str(payload.get("hash") or "").lower(),
        name=name,
        state=state,
        raw_state=raw_state,
        progress=progress,
        bytes_done=done,
        bytes_total=size,
        download_speed=_int(payload.get("dlspeed")),
        eta_seconds=eta,
        seeds=seeds,
        leechers=leechers,
        peers=seeds + leechers,
        swarm_seeds=_count(payload.get("num_complete")),
        swarm_leechers=_count(payload.get("num_incomplete")),
        save_path=save_path,
        content_path=content_path,
        error=error_text,
        category=str(payload.get("category") or "") or None,
        added_on=_optional_int(payload.get("added_on")),
        amount_left=amount_left,
    )


def _looks_private(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return True
    if parsed.username or parsed.password:
        return True
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() in _MAGNET_QUERY_KEYS:
            return True
    return False


def _coerce_source(source: TorrentSource | str | bytes) -> TorrentSource:
    if isinstance(source, TorrentSource):
        return source
    if isinstance(source, (bytes, bytearray)):
        return TorrentSource.torrent_file(bytes(source))
    if isinstance(source, str):
        if source.lower().startswith("magnet:"):
            return TorrentSource.magnet(source)
        return TorrentSource.torrent_url(source)
    raise TypeError("source must be a TorrentSource, a magnet/URL string or torrent bytes")


def _safe_relative_name(name: str) -> str:
    value = name.replace("\x00", "").replace("\\", "/")
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        value = value[2:]
    parts = [part for part in value.split("/") if part not in {"", ".", ".."}]
    return "/".join(parts) or "unnamed"


def _fold_name(name: str | None) -> str | None:
    if not name:
        return None
    folded = "".join(character.casefold() if character.isalnum() else " " for character in name)
    folded = " ".join(folded.split())
    return folded or None


def _choose_new_torrent(
    candidates: list[Mapping[str, object]],
    wanted: str | None,
    original: str | None,
) -> Mapping[str, object] | None:
    if not candidates:
        return None
    ordered = sorted(
        candidates,
        key=lambda item: (_int(item.get("added_on")), str(item.get("hash") or "")),
        reverse=True,
    )
    if wanted:
        exact = [item for item in ordered if item.get("name") == original]
        if exact:
            return exact[0]
        folded = [
            item
            for item in ordered
            if (candidate := _fold_name(str(item.get("name") or ""))) is not None
            and (wanted in candidate or candidate in wanted)
        ]
        if folded:
            return folded[0]
        # A name is known and nothing matched it: never adopt the only
        # recently-added torrent just because it is alone.  It may belong to
        # a concurrent acquisition or an external qBittorrent user.
        return None
    if len(ordered) == 1:
        return ordered[0]
    return None


def _torrent_filename(name: str | None) -> str:
    stem = (name or "torrent").strip() or "torrent"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)[:80] or "torrent"
    return stem if stem.endswith(".torrent") else f"{stem}.torrent"


def _require_hash(info_hash: str) -> str:
    normalized = normalize_info_hash(info_hash)
    if normalized is None:
        raise ValueError("info_hash must be a 40-character hex or 32-character base32 hash")
    return normalized


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        raise QBittorrentError("qBittorrent returned invalid JSON") from None


def _int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _count(value: object) -> int:
    return max(0, _int(value))


def _progress(value: object) -> float:
    try:
        progress = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return min(1.0, max(0.0, progress))


def _bool(value: bool) -> str:
    return "true" if value else "false"
