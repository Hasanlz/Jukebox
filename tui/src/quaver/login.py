"""Service settings screen (formerly the Qobuz login screen).

Quaver no longer logs in to Qobuz.  This modal edits the Torznab indexer and
qBittorrent endpoints, the library preferences, and can test both services
without blocking the UI.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import replace

from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Select, Static, Switch

from jukebox.torrent import (
    AuthenticationError,
    QBittorrentClient,
    QBittorrentConfig,
    TorznabIndexer,
    torznab_from_url,
)

from .input import SafeInput
from .settings import Settings, indexer_categories

_QUALITY_OPTIONS = [
    ("CD (16/44.1)", "cd"),
    ("Hi-Res 96 (24/96)", "hires96"),
    ("Hi-Res 192 (24/192)", "hires"),
]
_PLATFORM_OPTIONS = [
    ("Deezer", "deezer"),
    ("Qobuz", "qobuz"),
    ("Tidal", "tidal"),
]


# ---------------------------------------------------------------------------
# Service builders and probes (monkeypatched by offline tests)
# ---------------------------------------------------------------------------


def build_indexer(settings: Settings) -> TorznabIndexer:
    if not settings.indexer_url.strip():
        raise ValueError("Torznab URL is not set")
    if not settings.indexer_api_key.strip():
        raise ValueError("Torznab API key is not set")
    return torznab_from_url(
        settings.indexer_url.strip(),
        settings.indexer_api_key.strip(),
        categories=indexer_categories(settings),
        timeout=settings.indexer_timeout,
    )


def build_client(settings: Settings) -> QBittorrentClient:
    if not settings.qbittorrent_url.strip():
        raise ValueError("qBittorrent URL is not set")
    if not settings.qbittorrent_api_key.strip() and not (
        settings.qbittorrent_username.strip()
        and settings.qbittorrent_password
    ):
        raise ValueError(
            "qBittorrent needs a username and password, or an API key"
        )
    return QBittorrentClient(
        QBittorrentConfig(
            url=settings.qbittorrent_url.strip(),
            username=settings.qbittorrent_username.strip() or None,
            password=settings.qbittorrent_password or None,
            api_key=settings.qbittorrent_api_key.strip() or None,
            category=settings.qbittorrent_category.strip() or None,
            save_path=settings.qbittorrent_save_path.strip() or None,
            stall_timeout=settings.qbittorrent_stall_timeout or None,
            completion_timeout=settings.qbittorrent_completion_timeout,
        )
    )


def test_indexer(settings: Settings) -> str:
    """Probe the Torznab endpoint; return a short success message."""
    indexer: TorznabIndexer | None = None
    try:
        indexer = build_indexer(settings)
        caps = getattr(indexer, "caps", None)
        if callable(caps):
            caps()
        else:  # a minimal fake still makes one request
            indexer.search("")
        return "indexer OK"
    finally:
        close = getattr(indexer, "close", None)
        if callable(close):
            close()


def test_qbittorrent(settings: Settings) -> str:
    """Probe qBittorrent; return the application version on success."""
    client: QBittorrentClient | None = None
    try:
        client = build_client(settings)
        version = client.version()
        return f"qBittorrent OK ({version})"
    except AuthenticationError:
        raise ValueError("qBittorrent rejected the credentials") from None
    finally:
        if client is not None:
            client.close()


class TestFinished(Message):
    def __init__(self, service: str, ok: bool, text: str) -> None:
        super().__init__()
        self.service = service
        self.ok = ok
        self.text = text


class ServiceSettingsScreen(ModalScreen[Settings | None]):
    """Edit services and library preferences; ``dismiss(Settings)`` on save."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        ("ctrl+s", "save", "Save"),
    ]

    CSS = """
#service-grid {
    align: center middle;
}

#service-box {
    width: 96;
    max-width: 100%;
    height: 46;
    max-height: 100%;
    padding: 1 2;
    border: round $accent;
}

#service-fields {
    height: 1fr;
}

.service-title {
    text-style: bold;
    margin-bottom: 1;
}

.section {
    color: $accent;
    text-style: bold;
    margin: 1 0 0 0;
}

#service-box Input {
    margin-bottom: 1;
}

.row {
    height: auto;
    margin-bottom: 1;
}

.row Input {
    width: 1fr;
}

.row-label {
    width: 22;
    color: $text-muted;
}

.toggle-label {
    margin-left: 1;
}

.buttons {
    height: auto;
    margin-top: 1;
}

.buttons Button {
    margin-right: 1;
}

#test-result {
    height: 2;
    margin-top: 1;
}

#test-result.ok {
    color: $success;
}

#test-result.fail {
    color: $error;
}
"""

    def __init__(
        self,
        settings: Settings,
        *,
        indexer_probe: Callable[[Settings], str] = test_indexer,
        client_probe: Callable[[Settings], str] = test_qbittorrent,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._indexer_probe = indexer_probe
        self._client_probe = client_probe
        self._probes: dict[str, Callable[[Settings], str]] = {
            "indexer": indexer_probe,
            "qbittorrent": client_probe,
        }

    # -- layout ---------------------------------------------------------

    def compose(self) -> ComposeResult:
        s = self._settings
        with Container(id="service-grid"):
            with Vertical(id="service-box"):
                yield Static("Service settings", classes="service-title")

                with VerticalScroll(id="service-fields"):
                    yield Static("Library", classes="section")
                    yield self._field(
                        "download directory", "download-dir", s.download_dir
                    )
                    yield self._field(
                        "directory template", "dir-template", s.dir_template
                    )
                    yield self._field(
                        "file template", "file-template", s.file_template
                    )
                    with Horizontal(classes="row"):
                        yield Label("quality ceiling", classes="row-label")
                        yield Select(
                            _QUALITY_OPTIONS,
                            value=s.quality
                            if s.quality in {v for _, v in _QUALITY_OPTIONS}
                            else "hires",
                            allow_blank=False,
                            id="quality",
                        )
                    with Horizontal(classes="row"):
                        yield Label("min seeders", classes="row-label")
                        yield SafeInput(value=str(s.min_seeders), id="min-seeders")
                    with Horizontal(classes="row"):
                        yield Switch(value=s.lyrics, id="lyrics")
                        yield Label("save .lrc lyrics", classes="toggle-label")
                        yield Switch(value=s.keep_torrents, id="keep-torrents")
                        yield Label("keep torrents seeding", classes="toggle-label")

                    yield Static("Search", classes="section")
                    with Horizontal(classes="row"):
                        yield Label("metadata platform", classes="row-label")
                        yield Select(
                            _PLATFORM_OPTIONS,
                            value=s.metadata_platform
                            if s.metadata_platform
                            in {v for _, v in _PLATFORM_OPTIONS}
                            else "deezer",
                            allow_blank=False,
                            id="metadata-platform",
                        )
                    yield self._field(
                        "limit per run (0 = all)", "limit", str(s.limit)
                    )

                    yield Static("Torznab indexer", classes="section")
                    yield self._field("URL", "indexer-url", s.indexer_url)
                    yield self._field(
                        "API key",
                        "indexer-api-key",
                        s.indexer_api_key,
                        password=True,
                    )
                    yield self._field(
                        "categories", "indexer-categories", s.indexer_categories
                    )

                    yield Static("qBittorrent", classes="section")
                    yield self._field("URL", "qbittorrent-url", s.qbittorrent_url)
                    yield self._field(
                        "username", "qbittorrent-username", s.qbittorrent_username
                    )
                    yield self._field(
                        "password",
                        "qbittorrent-password",
                        s.qbittorrent_password,
                        password=True,
                    )
                    yield self._field(
                        "API key",
                        "qbittorrent-api-key",
                        s.qbittorrent_api_key,
                        password=True,
                    )
                    yield self._field(
                        "category", "qbittorrent-category", s.qbittorrent_category
                    )
                    yield self._field(
                        "save path",
                        "qbittorrent-save-path",
                        s.qbittorrent_save_path,
                    )
                    yield self._field(
                        "stall timeout (s)",
                        "qbittorrent-stall-timeout",
                        f"{s.qbittorrent_stall_timeout:g}",
                    )
                    yield self._field(
                        "completion timeout (s)",
                        "qbittorrent-completion-timeout",
                        f"{s.qbittorrent_completion_timeout:g}",
                    )

                with Horizontal(classes="buttons"):
                    yield Button("Save", variant="primary", id="save")
                    yield Button("Cancel", id="cancel")
                    yield Button("Test indexer", id="test-indexer")
                    yield Button("Test qBittorrent", id="test-qbittorrent")
                yield Label("", id="test-result")

    @staticmethod
    def _field(
        placeholder: str, widget_id: str, value: str, *, password: bool = False
    ) -> Horizontal:
        return Horizontal(
            Label(placeholder, classes="row-label"),
            SafeInput(value=value, password=password, id=widget_id),
            classes="row",
        )

    # -- reading the form ----------------------------------------------

    def _value(self, widget_id: str) -> str:
        return self.query_one(f"#{widget_id}", Input).value.strip()

    def collect(self) -> Settings:
        # Build a fresh object: probing (and cancelling) must never leak form
        # values into the live settings owned by MainScreen.
        s = replace(self._settings)
        s.download_dir = self._value("download-dir") or s.download_dir
        s.dir_template = self._value("dir-template") or s.dir_template
        s.file_template = self._value("file-template") or s.file_template
        quality = self.query_one("#quality", Select).value
        if isinstance(quality, str):
            s.quality = quality
        try:
            seeders = int(self._value("min-seeders"))
        except ValueError:
            seeders = s.min_seeders
        s.min_seeders = max(0, seeders)
        s.lyrics = self.query_one("#lyrics", Switch).value
        s.keep_torrents = self.query_one("#keep-torrents", Switch).value
        platform = self.query_one("#metadata-platform", Select).value
        if isinstance(platform, str):
            s.metadata_platform = platform
        try:
            limit = int(self._value("limit"))
        except ValueError:
            limit = s.limit
        s.limit = max(0, limit)
        s.indexer_url = self._value("indexer-url")
        s.indexer_api_key = self._value("indexer-api-key")
        s.indexer_categories = self._value("indexer-categories")
        s.qbittorrent_url = self._value("qbittorrent-url")
        s.qbittorrent_username = self._value("qbittorrent-username")
        # Passwords are taken verbatim: stripping a password changes it.
        s.qbittorrent_password = self.query_one(
            "#qbittorrent-password", Input
        ).value
        s.qbittorrent_api_key = self.query_one(
            "#qbittorrent-api-key", Input
        ).value.strip()
        s.qbittorrent_category = self._value("qbittorrent-category")
        s.qbittorrent_save_path = self._value("qbittorrent-save-path")
        s.qbittorrent_stall_timeout = self._seconds(
            "qbittorrent-stall-timeout",
            default=s.qbittorrent_stall_timeout,
            allow_zero=True,
        )
        s.qbittorrent_completion_timeout = self._seconds(
            "qbittorrent-completion-timeout",
            default=s.qbittorrent_completion_timeout,
            allow_zero=False,
        )
        return s

    def _seconds(
        self, widget_id: str, *, default: float, allow_zero: bool
    ) -> float:
        try:
            value = float(self._value(widget_id))
        except ValueError:
            return default
        if not math.isfinite(value):
            return default
        if value < 0 or (not allow_zero and value <= 0):
            return default
        return value

    # -- actions --------------------------------------------------------

    @on(Button.Pressed, "#save")
    def save_pressed(self) -> None:
        self.action_save()

    def action_save(self) -> None:
        self.dismiss(self.collect())

    @on(Button.Pressed, "#cancel")
    def cancel_pressed(self) -> None:
        self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#test-indexer")
    def test_indexer_pressed(self) -> None:
        self._start_test("indexer")

    @on(Button.Pressed, "#test-qbittorrent")
    def test_qbittorrent_pressed(self) -> None:
        self._start_test("qbittorrent")

    def _start_test(self, service: str) -> None:
        self._set_result("testing…", ok=None)
        self._run_test(service, self.collect())

    @work(thread=True, group="service-test", exclusive=True)
    def _run_test(self, service: str, snapshot: Settings) -> None:
        def probe() -> str:
            return self._probes[service](snapshot)

        try:
            text = probe()
        except Exception as error:  # noqa: BLE001 - shown to the user
            self.post_message(
                TestFinished(service, False, str(error) or type(error).__name__)
            )
            return
        self.post_message(TestFinished(service, True, text))

    @on(TestFinished)
    def test_finished(self, event: TestFinished) -> None:
        label = "indexer" if event.service == "indexer" else "qBittorrent"
        prefix = "PASS" if event.ok else "FAIL"
        self._set_result(f"{prefix}: {label} — {event.text}", ok=event.ok)

    def _set_result(self, text: str, *, ok: bool | None) -> None:
        try:
            widget = self.query_one("#test-result", Label)
        except Exception:
            return
        widget.update(text)
        widget.set_classes("ok" if ok else "fail" if ok is False else "")
