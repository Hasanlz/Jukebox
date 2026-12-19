"""Quaver — a Textual front end for the torrent acquisition backend.

The TUI is a composition layer: URL intake, queue v2, Torznab search, release
selection and import all come from :mod:`jukebox`.  Widgets render
values and forward user intent; they never implement torrent logic of their
own.

There is no Qobuz login and no streaming.  Playback only ever opens a file
that the importer (or an earlier release) already put on disk.
"""

from __future__ import annotations

import signal
import threading
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    LoadingIndicator,
    ProgressBar,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
)

from jukebox.deezer._metadata import DeezerMetadata
from jukebox.deezer._search import enrich_occurrences
from jukebox.domain import Album, Quality, Release, Track
from jukebox.intake import (
    IntakeItem,
    MetadataPlatform,
    collect,
    occurrences_for,
)
from jukebox.lyrics import LrcLib
from jukebox.naming import Naming
from jukebox.qobuz.metadata import QobuzMetadata
from jukebox.queue import SqliteQueue
from jukebox.queue._model import (
    Acquisition,
    WantedOccurrence,
    release_identity,
)
from jukebox.spotify.factory import make_spotify
from jukebox.tidal.metadata import TidalMetadata
from jukebox.torrent import (
    ImportOptions,
    IndexerError,
    LibraryImporter,
    QBittorrentClient,
    QBittorrentConfig,
    choose,
    plan,
    redact,
    search_queries,
    torznab_from_url,
)
from jukebox.torrent._match import CandidateCache, Selection

from .holds import Holds
from .indexer import ParsedIndexer
from .input import SafeInput
from .login import ServiceSettingsScreen
from .net import normalize_proxy_env
from .player import detect_player
from .settings import (
    Settings,
    indexer_categories,
    load as load_settings,
    save as save_settings,
)
from .spectrum import Spectrum
from .worker import (
    AcquisitionWorker,
    RunControls,
    WorkerEvent,
    WorkerEventMessage,
    WorkerServices,
    retry_occurrences,
)

_UNSET = object()

_QUALITY_OPTIONS = [
    ("CD (16/44.1)", "cd"),
    ("Hi-Res 96 (24/96)", "hires96"),
    ("Hi-Res 192 (24/192)", "hires"),
]
_QUALITY_VALUES = {
    "cd": Quality.CD,
    "hires96": Quality.HIRES_96,
    "hires": Quality.HIRES_192,
}
_PLATFORM_OPTIONS = [
    ("Deezer", "deezer"),
    ("Qobuz", "qobuz"),
    ("Tidal", "tidal"),
]

_SEEK_WIDTH = 24
_SPECTRUM_WIDTH = 24

_GLYPHS = {
    "pending": "·",
    "held": "⏸",
    "searching": "⌕",
    "selected": "☑",
    "downloading": "⬇",
    "importing": "⇩",
    "complete": "✔",
    "failed": "✘",
    "unmatched": "?",
}


def _literal(value: str) -> Text:
    """Render external text as-is instead of parsing it as Rich markup."""
    return Text(str(value))


def _quality(name: str) -> Quality:
    return _QUALITY_VALUES.get(name, Quality.HIRES_192)


def _quality_name(quality: Quality) -> str:
    return next(
        (name for name, value in _QUALITY_VALUES.items() if value == quality),
        "hires",
    )


def _quality_spec(quality: Quality | None) -> str:
    if quality is Quality.HIRES_192:
        return "24/192"
    if quality is Quality.HIRES_96:
        return "24/96"
    if quality is Quality.CD:
        return "16/44.1"
    if quality is Quality.LOSSY:
        return "MP3"
    return "unknown"


def _human_bytes(n: int | None) -> str:
    if n is None:
        return ""
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def _human_speed(speed: int | None) -> str:
    if not speed:
        return ""
    if speed >= 1_000_000:
        return f"{speed / 1_000_000:.1f} MB/s"
    if speed >= 1_000:
        return f"{speed / 1_000:.0f} kB/s"
    return f"{speed} B/s"


def _release_spec(release: Release | None) -> str:
    if release is None:
        return ""
    parsed = release.parsed or {}
    fmt = parsed.get("format")
    depth = parsed.get("bit_depth")
    rate = parsed.get("sample_rate")
    if fmt and depth and rate:
        return f"{fmt} {int(depth)}/{float(rate):g}"
    if fmt:
        return f"{fmt} {_quality_spec(release.quality)}".strip()
    return _quality_spec(release.quality)


def _release_label(release: Release | None) -> str:
    if release is None:
        return ""
    indexer = f" · {release.indexer}" if release.indexer else ""
    return redact(f"{release.title}{indexer}")


def _build_platforms() -> dict[str, MetadataPlatform]:
    """The four metadata-only adapters intake can resolve URLs with.

    Spotify has no login path: the factory picks the public embed adapter unless
    client credentials happen to be in the environment.
    """

    return {
        "spotify": make_spotify(),
        "deezer": DeezerMetadata(),
        "qobuz": QobuzMetadata(),
        "tidal": TidalMetadata(),
    }


def _track_item(track: Track) -> IntakeItem:
    platform = track.platform or "deezer"
    return IntakeItem(
        url="",
        platform=platform,
        kind="track",
        native_id=track.native_id or track.id,
        metadata=track,
        tracks=[track],
    )


def _album_item(album: Album, tracks: list[Track]) -> IntakeItem:
    platform = album.platform or "deezer"
    return IntakeItem(
        url="",
        platform=platform,
        kind="album",
        native_id=album.native_id or album.id,
        metadata=album,
        tracks=tracks,
    )


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


class Notice(Message):
    def __init__(self, level: str, text: str) -> None:
        super().__init__()
        self.level = level
        self.text = text


class SearchResults(Message):
    def __init__(self, query: str, platform: str, tracks, albums) -> None:
        super().__init__()
        self.query = query
        self.platform = platform
        self.tracks = tracks
        self.albums = albums


@dataclass(slots=True)
class PreviewRow:
    kind: str  # item | acquisition | selected | rejected | unmatched
    name: str
    artist: str = ""
    detail: str = ""


class Previewed(Message):
    def __init__(
        self,
        url: str,
        rows: list[PreviewRow],
        occurrences: list[WantedOccurrence],
        failures: list[str],
        note: str = "",
        token: int = 0,
    ) -> None:
        super().__init__()
        self.url = url
        self.rows = rows
        self.occurrences = occurrences
        self.failures = failures
        self.note = note
        self.token = token


class Ingested(Message):
    def __init__(self, added: int, skipped: int, message: str = "") -> None:
        super().__init__()
        self.added = added
        self.skipped = skipped
        self.message = message


# ---------------------------------------------------------------------------
# Main screen
# ---------------------------------------------------------------------------


class MainScreen(Screen):
    BINDINGS = [
        ("ctrl+c", "app.quit", "Quit"),
        ("ctrl+q", "app.quit", "Quit"),
        ("s", "toggle_pause", "Pause/Resume queue"),
        ("r", "retry_failed", "Retry failed"),
        ("slash", "focus_search", "Search"),
        ("comma", "settings", "Settings"),
        ("space", "play_toggle", "Play/Pause"),
        ("d", "download_row", "Queue highlighted"),
        ("h", "hold_row", "Hold/Resume"),
        ("enter", "row_action", "Queue / Play / Hold"),
    ]
    CSS = """
#top {
    height: auto;
    padding: 0 1;
}

#url {
    width: 1fr;
    min-width: 10;
}

#top Button {
    width: auto;
    min-width: 6;
}

#quality {
    width: 20;
}

#tabs {
    height: 1fr;
}

#search-row {
    height: auto;
}

#spotlight {
    width: 1fr;
}

#platform {
    width: 18;
}

#results {
    height: 1fr;
}

#status {
    height: 3;
    padding: 0 1;
}

#now {
    width: 1fr;
    color: $text-muted;
    padding-right: 1;
}

#progress {
    width: 30;
}

#counts {
    width: auto;
    min-width: 18;
    height: 1;
    color: $text-muted;
    padding-left: 1;
}

#player {
    height: 3;
    padding: 0 1;
}

#now-playing {
    width: 1fr;
    min-width: 12;
    height: 1;
    color: $success;
    padding-right: 1;
}

#player-time {
    width: 12;
    color: $text-muted;
    align: center middle;
}

#seek {
    width: 24;
    color: $text-muted;
    align: center middle;
}

#spectrum {
    width: 24;
    color: $success;
    align: center middle;
}

#player Button {
    width: auto;
    min-width: 3;
}

#player-backend {
    width: auto;
    max-width: 16;
    color: $text-muted;
    padding-left: 1;
}

/* Narrow terminals trade the decorative spectrum for the track label. */
#player.-narrow #spectrum {
    display: none;
}

#player.-narrow #player-backend {
    max-width: 12;
}

#searching {
    display: none;
    height: 3;
}
"""

    def __init__(
        self,
        settings: Settings,
        platforms: Mapping[str, MetadataPlatform],
        services: WorkerServices,
        *,
        services_factory: Callable[[Settings], WorkerServices],
        db_path: Path,
        root: Path,
        player=None,
        runner_factory=None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._platforms = platforms
        self._services = services
        self._services_factory = services_factory
        self._db_path = db_path
        self._root = root
        self._player = player if player is not None else detect_player()
        self._spectrum = Spectrum()
        self._runner_factory = runner_factory
        self._holds = Holds(db_path)
        self._worker: AcquisitionWorker | None = None
        self._controls: RunControls | None = None

        self._cols: tuple = ()
        self._queue_table: DataTable | None = None
        self._occurrences: dict[str, WantedOccurrence] = {}
        self._acquisitions: dict[str, Acquisition] = {}
        self._row_owner: dict[str, str | None] = {}
        self._row_acquisition: dict[str, str] = {}
        self._acq_rows: dict[str, str] = {}
        self._acq_states: dict[str, str] = {}
        self._row_states: dict[str, str] = {}
        self._row_progress: dict[str, float | None] = {}
        self._row_speed: dict[str, int | None] = {}
        self._row_seeders: dict[str, int | None] = {}
        self._releases: dict[str, Release] = {}
        self._torrents: dict[str, str] = {}  # info_hash -> acquisition id
        self._active_acquisition: str | None = None
        self._searching = 0
        self._results: dict[str, Track | Album] = {}
        self._highlight_result: Track | Album | None = None
        self._highlight_occurrence: str | None = None
        self._preview_occurrences: list[WantedOccurrence] = []
        self._preview_url: str | None = None
        self._preview_token = 0
        self._playing_path: str | None = None
        self._applying_settings = False
        # Textual reports `is_mounted` as false while `on_mount` runs, so widget
        # lookups are allowed during the synchronous mount hook as well.
        self._mounting = False

    # -- layout ---------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="top"):
            yield SafeInput(
                placeholder=(
                    "Paste a Spotify, Qobuz, Deezer or Tidal URL —"
                    " Find previews the release, Download queues it"
                ),
                id="url",
            )
            yield Button("Find", id="find")
            yield Button("Download", id="add", variant="primary")
            yield Select(
                _QUALITY_OPTIONS,
                value=self._settings.quality,
                allow_blank=False,
                id="quality",
            )
            yield Button("Pause", id="pause")
            yield Button("Retry failed", id="retry")
            yield Button("Settings", id="settings")
        with TabbedContent(id="tabs"):
            with TabPane("Queue", id="queue-pane"):
                yield DataTable(id="queue", cursor_type="row")
            with TabPane("Search", id="search-pane"):
                with Vertical():
                    with Horizontal(id="search-row"):
                        yield SafeInput(
                            placeholder="Search the metadata catalogue",
                            id="search",
                        )
                        yield Select(
                            _PLATFORM_OPTIONS,
                            value=self._settings.metadata_platform,
                            allow_blank=False,
                            id="platform",
                        )
                    yield LoadingIndicator(id="searching")
                    yield DataTable(id="results", cursor_type="row")
            with TabPane("Log", id="log-pane"):
                yield RichLog(id="log", markup=True, max_lines=2000)
        with Horizontal(id="player"):
            yield Button("▶", id="play-toggle", variant="success")
            yield Static("", id="now-playing")
            yield Static("", id="player-time")
            yield Static("", id="seek")
            yield Static("", id="spectrum")
            yield Button("Vol -", id="vol-down")
            yield Button("Vol +", id="vol-up")
            yield Static("", id="player-backend")
        with Horizontal(id="status"):
            yield Static("", id="now")
            yield ProgressBar(show_eta=False, id="progress")
            yield Static("", id="counts")
        yield Footer()

    def on_mount(self) -> None:
        self._mounting = True
        try:
            table = self.query_one("#queue", DataTable)
            table.zebra_stripes = True
            self._cols = table.add_columns(
                "State",
                "Artist",
                "Title",
                "Album",
                "Progress",
                "Speed",
                "Seeders",
                "Release",
                "Note",
            )
            self._queue_table = table
            results = self.query_one("#results", DataTable)
            results.zebra_stripes = True
            results.add_columns("Type", "Name", "Artist", "Detail")
            self._load_queue()
            self._start_worker()
            self._update_counts()
            backend = getattr(self._player, "state", None) and self._player.state.backend
            self.query_one("#player-backend", Static).update(
                backend or "no player (install mpv or ffplay)"
            )
            self.log_line(f"library: {self._root}")
            if self._settings.indexer_url and self._settings.qbittorrent_url:
                self.log_line("services configured — queue is live")
            else:
                self.log_line(
                    "configure the indexer and qBittorrent in Settings (,)", error=True
                )
            self._apply_player_layout(self.size.width)
        finally:
            self._mounting = False

    def on_resize(self, event: events.Resize) -> None:
        self._apply_player_layout(event.size.width)

    def _apply_player_layout(self, width: int) -> None:
        """Drop non-essential player controls when the terminal is narrow."""
        player = self._widget("#player", Horizontal)
        if player is not None:
            player.set_class(width < 110, "-narrow")

    def shutdown(self) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker.join(timeout=2.0)
        _close(self._services.indexer)
        _close(self._services.client)
        self._spectrum.close()
        self._player.close()
        self._holds.close()

    # -- services / worker ---------------------------------------------

    def _start_worker(self) -> None:
        if self._services.indexer is None or self._services.client is None:
            return
        if self._worker is not None:
            return
        controls = RunControls(self._holds.all())
        self._controls = controls
        self._worker = AcquisitionWorker(
            self.app,
            self._db_path,
            self._services,
            controls=controls,
            runner_factory=self._runner_factory,
        )
        self._worker.start()

    def _stop_worker(self) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker.join(timeout=2.0)
            self._worker = None
            self._controls = None

    def apply_settings(self, settings: Settings) -> None:
        previous = self._services
        old_root = self._root
        old_db = self._db_path
        new_root = Path(settings.download_dir).expanduser()
        root_changed = new_root != old_root
        # A database that still lives at the default root/.queue.sqlite3
        # follows the library; an explicit --db path stays put.
        db_follows_root = old_db == old_root / ".queue.sqlite3"
        self._settings = settings
        self._services = self._services_factory(settings)
        previous_closed = False
        if root_changed:
            if self._worker is not None:
                self._stop_worker()
            # The worker is stopped (or was absent), so the old bundle can be
            # retired before a fresh worker starts on the new queue path.
            self._close_previous(previous)
            previous_closed = True
            new_root.mkdir(parents=True, exist_ok=True)
            self._root = new_root
            if db_follows_root:
                new_db = new_root / ".queue.sqlite3"
                self._holds.close()
                self._migrate_queue_db(old_db, new_db)
                self._db_path = new_db
                self._holds = Holds(new_db)
            self._load_queue()
            self._update_counts()
            self.log_line(f"library: {self._root}")
        if self._services.indexer is None or self._services.client is None:
            # Do not leave a worker polling an incomplete bundle.  Stop it so
            # nothing is still using the previous clients, then retire them.
            if self._worker is not None:
                self._stop_worker()
            if not previous_closed:
                self._close_previous(previous)
            self.log_line(
                "services incomplete — queue paused until Settings is filled in",
                error=True,
            )
        elif self._worker is not None:
            # The worker closes the previous bundle once its current cycle has
            # released the active torrent (or immediately when it is idle).
            self._worker.reconfigure(self._services)
        else:
            self._start_worker()
            if not previous_closed:
                self._close_previous(previous)
        self._applying_settings = True
        try:
            self.query_one("#quality", Select).value = settings.quality
            self.query_one("#platform", Select).value = settings.metadata_platform
        finally:
            self._applying_settings = False
        self.log_line("settings saved")

    def _migrate_queue_db(self, old_db: Path, new_db: Path) -> None:
        """Move the default queue database to the new library root."""
        if old_db == new_db:
            return
        new_db.parent.mkdir(parents=True, exist_ok=True)
        if not old_db.exists():
            return
        if new_db.exists():
            self.log_line(
                f"queue already exists at {new_db} — keeping it;"
                f" previous queue left at {old_db}",
                error=True,
            )
            return
        old_db.replace(new_db)
        for suffix in ("-wal", "-shm", "-journal"):
            old_sidecar = Path(f"{old_db}{suffix}")
            if old_sidecar.exists():
                try:
                    old_sidecar.replace(Path(f"{new_db}{suffix}"))
                except OSError:
                    pass

    def _close_previous(self, previous: WorkerServices | None) -> None:
        """Close a bundle the UI replaced while no worker owns it any more."""
        if previous is None or previous is self._services:
            return
        for component in (previous.indexer, previous.client):
            if component is None:
                continue
            if component is self._services.indexer or component is self._services.client:
                continue
            _close(component)

    # -- queue rendering -------------------------------------------------

    def _open_queue(self) -> SqliteQueue:
        return SqliteQueue(self._db_path)

    def _load_queue(self) -> None:
        assert self._queue_table is not None
        self._queue_table.clear()
        self._occurrences.clear()
        self._acquisitions.clear()
        self._row_owner.clear()
        self._row_acquisition.clear()
        self._acq_rows.clear()
        self._acq_states.clear()
        self._row_states.clear()
        self._row_progress.clear()
        self._row_speed.clear()
        self._row_seeders.clear()
        queue = self._open_queue()
        try:
            acquisitions = queue.acquisitions()
            occurrences = queue.occurrences()
            torrents = {torrent.info_hash: torrent for torrent in queue.torrents()}
        finally:
            queue.close()
        grouped: dict[str, list[WantedOccurrence]] = {}
        for occurrence in occurrences:
            grouped.setdefault(occurrence.acquisition_id or "", []).append(occurrence)
        for acquisition in acquisitions:
            rows = grouped.get(acquisition.id, [])
            if not rows:
                continue
            self._add_acquisition_row(acquisition)
            for occurrence in rows:
                self._add_occurrence_row(occurrence)
        # An occurrence whose acquisition row was lost (old/corrupt DB) still
        # gets its own header, so one album never renders as unrelated rows.
        for acquisition_id, rows in grouped.items():
            if acquisition_id in self._acq_rows or not acquisition_id:
                continue
            acquisition = Acquisition.for_occurrence(rows[0])
            self._add_acquisition_row(acquisition)
            for occurrence in rows:
                self._add_occurrence_row(occurrence)
        for acquisition_id, row_key in self._acq_rows.items():
            record = next(
                (
                    item
                    for item in torrents.values()
                    if item.acquisition_id == acquisition_id
                ),
                None,
            )
            if record is not None:
                self._torrents[record.info_hash] = acquisition_id
                if record.progress is not None:
                    self._row_progress[row_key] = record.progress
                    self._set_cell(row_key, 4, f"{record.progress:.0%}")

    def _add_acquisition_row(self, acquisition: Acquisition) -> None:
        assert self._queue_table is not None
        key = f"acq:{acquisition.id}"
        self._acquisitions[acquisition.id] = acquisition
        self._acq_rows[acquisition.id] = key
        self._row_owner[key] = None
        self._row_acquisition[key] = acquisition.id
        state = acquisition.state.value
        self._row_states[key] = state
        self._queue_table.add_row(
            _GLYPHS.get(state, state),
            _literal(acquisition.artist),
            _literal(acquisition.title),
            _literal(acquisition.album or ""),
            "",
            "",
            "",
            _literal(_release_label(acquisition.selected)),
            _literal(
                acquisition.reason
                or f"{acquisition.kind} · {acquisition.attempts} attempt(s)"
            ),
            key=key,
        )

    def _add_occurrence_row(self, occurrence: WantedOccurrence) -> None:
        assert self._queue_table is not None
        key = f"occ:{occurrence.key}"
        self._occurrences[occurrence.key] = occurrence
        self._row_owner[key] = occurrence.acquisition_id
        self._row_acquisition[key] = occurrence.acquisition_id or ""
        state = occurrence.status.value
        if state == "pending" and occurrence.key in self._holds.all():
            state = "held"
        self._row_states[key] = state
        self._queue_table.add_row(
            _GLYPHS.get(state, state),
            _literal(occurrence.track.artist),
            _literal(f"  ↳ {occurrence.track.title}"),
            _literal(occurrence.track.album or ""),
            "",
            "",
            "",
            "",
            _literal(occurrence.reason or occurrence.imported_path or ""),
            key=key,
        )

    def _set_cell(self, row_key: str, index: int, value: str) -> None:
        if self._queue_table is None:
            return
        try:
            self._queue_table.update_cell(row_key, self._cols[index], _literal(value))
        except Exception:
            pass  # the table was rebuilt between an asynchronous event

    def _alive(self) -> bool:
        return self.is_mounted or self._mounting

    def _widget(self, selector: str, expect_type):
        if not self._alive():
            return None
        try:
            return self.query_one(selector, expect_type)
        except NoMatches:
            return None

    def _update_counts(self) -> None:
        counts = self._widget("#counts", Static)
        if counts is None:
            return
        active = {
            "pending",
            "held",
            "searching",
            "selected",
            "downloading",
            "importing",
        }
        # Acquisition headers and occurrence rows share ``_row_states``; the
        # counter describes wanted tracks, so only occurrence rows count.
        states = [
            state
            for key, state in self._row_states.items()
            if key.startswith("occ:")
        ]
        queued = sum(1 for state in states if state in active)
        done = sum(1 for state in states if state == "complete")
        failed = sum(
            1 for state in states if state in {"failed", "unmatched"}
        )
        counts.update(f"queued {queued}  ·  done {done}  ·  failed {failed}")

    def log_line(self, text: str, error: bool = False) -> None:
        log = self._widget("#log", RichLog)
        if log is None:
            return
        body = escape(str(text))
        log.write(f"[red]{body}[/red]" if error else body)

    # -- worker events ---------------------------------------------------

    def handle_worker_event(self, event: WorkerEvent) -> None:
        if not self._alive():
            return
        kind = event.kind
        if kind == "runner" and event.progress is not None:
            self._handle_progress(event.progress)
        elif kind == "torrent":
            self._handle_torrent(event)
        elif kind == "paused":
            self._set_paused(True)
            now = self._widget("#now", Static)
            if now is not None:
                now.update("paused")
        elif kind == "resumed":
            self._set_paused(False)
        elif kind == "idle":
            now = self._widget("#now", Static)
            if now is not None:
                now.update("idle")
            self._set_paused(self._worker.is_paused() if self._worker else False)
        elif kind == "error":
            self.log_line(event.text, error=True)
            self.notify(event.text, severity="error", markup=False)

    def _handle_progress(self, progress) -> None:
        event = progress
        acquisition = event.acquisition
        occurrence = event.occurrence
        kind = event.kind
        if acquisition is not None:
            self._active_acquisition = acquisition.id
            row = self._acq_rows.get(acquisition.id)
            if row is None:
                self._add_acquisition_row(acquisition)
                row = self._acq_rows.get(acquisition.id)
            if row is not None:
                if kind in {"searching", "selected", "downloading", "importing"}:
                    self._acq_states[acquisition.id] = kind
                    self._row_states[row] = kind
                    self._set_cell(row, 0, _GLYPHS.get(kind, kind))
                elif kind in {"failed", "unmatched"}:
                    # These terminate the acquisition; do not let an earlier
                    # active state mask the failure when the header refreshes.
                    self._acq_states.pop(acquisition.id, None)
                if event.release is not None:
                    self._releases[acquisition.id] = event.release
                    self._set_cell(row, 7, _release_label(event.release))
                if kind == "selected" and event.release is not None:
                    seeders = event.release.seeders
                    self._set_cell(
                        row, 6, "" if seeders is None else str(seeders)
                    )
                if kind == "importing":
                    self._set_cell(row, 4, "importing")
        if occurrence is not None:
            row = f"occ:{occurrence.key}"
            if row not in self._row_states:
                self._add_occurrence_row(occurrence)
            if kind == "done":
                self._row_states[row] = "complete"
                self._set_cell(row, 0, _GLYPHS["complete"])
                quality = _quality_spec(event.quality)
                note = event.path or ""
                if quality:
                    note = f"{quality} · {note}" if note else quality
                self._set_cell(row, 4, "")
                self._set_cell(row, 8, note)
                self.log_line(
                    f"done: {occurrence.track.artist} — {occurrence.track.title}"
                    f" ({quality})"
                )
            elif kind in {"unmatched", "failed"}:
                state = "unmatched" if kind == "unmatched" else "failed"
                self._row_states[row] = state
                self._set_cell(row, 0, _GLYPHS[state])
                self._set_cell(row, 8, event.reason or kind)
                self.log_line(
                    f"{state}: {occurrence.track.artist} —"
                    f" {occurrence.track.title} ({event.reason or kind})",
                    error=kind == "failed",
                )
        if acquisition is not None:
            self._refresh_acquisition_state(acquisition.id)
        if kind in {"done", "unmatched", "failed"}:
            self._update_counts()
        if kind == "searching":
            now = self._widget("#now", Static)
            if now is not None and acquisition is not None:
                now.update(
                    _literal(
                        f"searching: {acquisition.artist} — {acquisition.title}"
                    )
                )
        elif kind == "downloading" and event.progress is not None:
            bar = self._widget("#progress", ProgressBar)
            if bar is not None:
                bar.update(total=1.0, progress=max(0.0, min(1.0, event.progress)))
            now = self._widget("#now", Static)
            if now is not None and acquisition is not None:
                speed = _human_speed(event.speed)
                now.update(
                    _literal(
                        f"downloading: {acquisition.artist} — {acquisition.title}"
                        f" {event.progress:.0%}"
                        + (f" ({speed})" if speed else "")
                    )
                )
        elif kind == "importing":
            bar = self._widget("#progress", ProgressBar)
            if bar is not None:
                bar.update(progress=0, total=None)
            now = self._widget("#now", Static)
            if now is not None and acquisition is not None:
                now.update(
                    _literal(
                        f"importing: {acquisition.artist} — {acquisition.title}"
                    )
                )

    def _refresh_acquisition_state(self, acquisition_id: str) -> None:
        row = self._acq_rows.get(acquisition_id)
        if row is None:
            return
        states = [
            state
            for key, state in self._row_states.items()
            if key.startswith("occ:")
            and self._row_acquisition.get(key) == acquisition_id
        ]
        active = self._acq_states.get(acquisition_id)
        if not states and active is None:
            return
        if states and all(state == "complete" for state in states):
            state = "complete"
        elif active in {"searching", "selected", "downloading", "importing"}:
            # Acquisition-level events carry the real work state.  Occurrence
            # rows only report terminal outcomes, so they must not pull the
            # header back to pending while download/import is in progress.
            state = active
        elif any(state == "importing" for state in states):
            state = "importing"
        elif any(state in {"downloading", "searching"} for state in states):
            state = next(
                item
                for item in states
                if item in {"downloading", "searching"}
            )
        elif any(state == "failed" for state in states):
            state = "failed"
        elif any(state == "unmatched" for state in states):
            state = "unmatched"
        elif any(state == "held" for state in states):
            state = "held"
        else:
            state = "pending"
        if state in {"complete", "failed", "unmatched"}:
            self._acq_states.pop(acquisition_id, None)
        self._row_states[row] = state
        self._set_cell(row, 0, _GLYPHS.get(state, state))
        if state == "complete":
            self._set_cell(row, 4, "100%")
            self._set_cell(row, 5, "")
        elif state in {"failed", "unmatched"}:
            self._set_cell(row, 4, "")

    def _handle_torrent(self, event: WorkerEvent) -> None:
        if event.info_hash:
            acquisition_id = self._torrents.get(event.info_hash)
            if acquisition_id is None and event.info_hash:
                # The acquisition event arrives before the torrent event; the
                # latest active acquisition is the only one downloading.
                acquisition_id = self._active_acquisition
                if acquisition_id is not None:
                    self._torrents[event.info_hash] = acquisition_id
            row = self._acq_rows.get(acquisition_id or "")
            if row is not None:
                progress = event.torrent_progress
                if progress is not None:
                    self._row_progress[row] = progress
                    self._set_cell(row, 4, f"{progress:.0%}")
                    bar = self._widget("#progress", ProgressBar)
                    if bar is not None:
                        bar.update(total=1.0, progress=max(0.0, min(1.0, progress)))
                speed = _human_speed(event.speed)
                self._set_cell(row, 5, speed)
                self._set_cell(
                    row,
                    6,
                    "" if event.seeders is None else str(event.seeders),
                )
                # The runner's "downloading" event carries only the 0 % it
                # started at; live status events are what actually move the
                # percentage, so keep the status line in step with them.
                acquisition = self._acquisitions.get(acquisition_id or "")
                now = self._widget("#now", Static)
                if (
                    progress is not None
                    and acquisition is not None
                    and now is not None
                    and self._row_states.get(row) in {"downloading", "importing"}
                ):
                    now.update(
                        _literal(
                            f"downloading: {acquisition.artist} —"
                            f" {acquisition.title} {progress:.0%}"
                            + (f" ({speed})" if speed else "")
                        )
                    )
        if self._active_acquisition is None:
            self._active_acquisition = next(
                (
                    acq_id
                    for acq_id, row in self._acq_rows.items()
                    if self._row_states.get(row)
                    in {"searching", "selected", "downloading", "importing"}
                ),
                None,
            )

    # -- actions ---------------------------------------------------------

    def _set_paused(self, paused: bool) -> None:
        button = self._widget("#pause", Button)
        if button is not None:
            button.label = "Resume" if paused else "Pause"

    def action_toggle_pause(self) -> None:
        if self._worker is None:
            self.notify("configure the services first (,)", severity="warning")
            return
        if self._worker.is_paused():
            self._worker.resume()
            self._set_paused(False)
            self.log_line("resumed")
        else:
            self._worker.pause()
            self._set_paused(True)
            self.log_line("paused — active torrents are stopped")

    def action_retry_failed(self) -> None:
        queue = self._open_queue()
        try:
            count = retry_occurrences(queue)
        finally:
            queue.close()
        if not count:
            self.notify("nothing to retry — no failed or unmatched rows")
            return
        self._load_queue()
        self._update_counts()
        self.log_line(f"re-queued {count} row(s) for retry")
        self.notify(f"retrying {count} row(s)")
        if self._worker is not None:
            self._worker.kick()

    def action_hold_row(self) -> None:
        key = self._selected_occurrence_key()
        if key is None:
            return
        state = self._row_states.get(f"occ:{key}", "pending")
        if state == "held":
            self._resume_occurrence(key)
        else:
            self._hold_occurrence(key)

    def _selected_occurrence_key(self) -> str | None:
        table = self._queue_table
        if table is None or table.row_count == 0:
            return None
        try:
            row_key = table.coordinate_to_cell_key(
                Coordinate(table.cursor_row, 0)
            ).row_key
        except Exception:
            return None
        value = row_key.value
        if not isinstance(value, str) or not value.startswith("occ:"):
            return None
        return value[4:]

    def _hold_occurrence(self, key: str) -> None:
        occurrence = self._occurrences.get(key)
        if occurrence is None:
            return
        self._holds.add(key)
        self._row_states[f"occ:{key}"] = "held"
        self._set_cell(f"occ:{key}", 0, _GLYPHS["held"])
        if self._worker is not None:
            self._worker.hold(key, occurrence.acquisition_id)
        if occurrence.acquisition_id:
            self._refresh_acquisition_state(occurrence.acquisition_id)
        self.notify(f"held: {occurrence.track.title}", markup=False)

    def _resume_occurrence(self, key: str) -> None:
        occurrence = self._occurrences.get(key)
        self._holds.remove(key)
        self._row_states[f"occ:{key}"] = "pending"
        self._set_cell(f"occ:{key}", 0, _GLYPHS["pending"])
        if self._worker is not None:
            self._worker.release(key)
        if occurrence is not None and occurrence.acquisition_id:
            self._refresh_acquisition_state(occurrence.acquisition_id)
        self.notify(
            f"resumed: {occurrence.track.title if occurrence else key}",
            markup=False,
        )

    def action_download_row(self) -> None:
        if self._highlight_result is not None:
            self._queue_result(self._highlight_result)
        elif self._preview_occurrences:
            self._queue_occurrences(self._preview_occurrences, "preview")
        else:
            self.notify("no search result highlighted")

    def action_row_action(self) -> None:
        if self._queue_table is not None and self._queue_table.has_focus:
            self.action_hold_resume_row()
            return
        if self._highlight_result is not None:
            self._queue_result(self._highlight_result)
            return
        if self._preview_occurrences:
            self._queue_occurrences(self._preview_occurrences, "preview")
            return
        self.action_hold_resume_row()

    def action_hold_resume_row(self) -> None:
        key = self._selected_occurrence_key()
        if key is not None:
            state = self._row_states.get(f"occ:{key}", "pending")
            if state == "complete":
                self._play_occurrence(key)
            elif state == "held":
                self._resume_occurrence(key)
            else:
                self._hold_occurrence(key)
            return
        # Enter on an acquisition header: hold/resume nothing, but show the
        # acquisition's wanted rows are grouped underneath.
        self.notify("select a track row to hold or play")

    @on(DataTable.RowSelected, "#queue")
    def queue_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_hold_resume_row()

    def action_focus_search(self) -> None:
        self.query_one("#tabs", TabbedContent).active = "search-pane"
        self.query_one("#search", Input).focus()

    def action_settings(self) -> None:
        self.app.push_screen(
            ServiceSettingsScreen(self._settings),
            callback=self._apply_settings,
        )

    def _apply_settings(self, settings: Settings | None) -> None:
        if settings is None or not self._alive():
            return
        save_settings(settings)
        self.apply_settings(settings)

    # -- player (local files only) --------------------------------------

    def _local_path(self, occurrence: WantedOccurrence) -> Path | None:
        imported = occurrence.imported_path
        if imported:
            path = Path(imported)
            if path.is_file():
                return path
        naming = Naming(
            self._settings.dir_template,
            self._settings.file_template,
            root=self._root,
        )
        for extension in (".flac", ".mp3"):
            candidate = naming.path_for(occurrence.track, extension=extension)
            if candidate.is_file():
                return candidate
        return None

    def _play_occurrence(self, key: str) -> None:
        occurrence = self._occurrences.get(key)
        if occurrence is None:
            return
        path = self._local_path(occurrence)
        if path is None:
            self.notify(
                "not imported yet — playback only opens local library files",
                severity="warning",
            )
            return
        self._start_playback(path, occurrence.track)

    def _start_playback(self, source: str | Path, track: Track) -> None:
        path = Path(source)
        if not path.is_file():
            self.notify(
                "refusing to play a non-existent or streaming source",
                severity="error",
            )
            return
        self._player.play(path, f"♪ {track.artist} — {track.title}")
        if not self._player.state.loaded:
            error = getattr(self._player.state, "error", "")
            if error:
                self.notify(f"playback failed: {error}", severity="error")
            else:
                self.notify(
                    "playback needs mpv or ffplay to be installed",
                    severity="warning",
                )
            return
        self._playing_path = str(path)
        self._spectrum.start(str(path))
        toggle = self._widget("#play-toggle", Button)
        if toggle is not None:
            toggle.label = "⏸"
        self.log_line(f"playing: {track.artist} — {track.title}")

    def action_play_toggle(self) -> None:
        """space/▶: pause or resume the local file that is playing."""
        state = self._player.poll()
        if state.loaded:
            self._player.toggle()
            return
        key = self._selected_occurrence_key()
        if key is not None:
            self._play_occurrence(key)
            return
        self.notify("select a completed queue row, then press space")

    def _refresh_player(self) -> None:
        state = self._player.poll()
        toggle = self._widget("#play-toggle", Button)
        now_playing = self._widget("#now-playing", Static)
        player_time = self._widget("#player-time", Static)
        seek = self._widget("#seek", Static)
        spectrum_widget = self._widget("#spectrum", Static)
        if toggle is not None:
            toggle.label = "⏸" if state.loaded and not state.paused else "▶"
        if now_playing is not None:
            now_playing.update(_literal(state.label))
        if player_time is not None:
            if state.loaded:
                pos = int(state.position)
                dur = int(state.duration) if state.duration else None
                if dur:
                    player_time.update(
                        f"{pos // 60}:{pos % 60:02d} / {dur // 60}:{dur % 60:02d}"
                    )
                else:
                    player_time.update(f"{pos // 60}:{pos % 60:02d}")
            else:
                player_time.update("")
        if seek is not None:
            if state.loaded and state.duration:
                frac = max(0.0, min(1.0, state.position / state.duration))
                filled = int(frac * _SEEK_WIDTH)
                bar = (
                    "━" * filled + "╸" + "━" * (_SEEK_WIDTH - filled - 1)
                    if filled < _SEEK_WIDTH
                    else "━" * _SEEK_WIDTH
                )
                seek.update(f"[cyan]{bar}[/cyan]")
            else:
                seek.update("")
        if spectrum_widget is not None:
            if state.loaded and not state.paused:
                spectrum_widget.update(
                    f"[green]{self._spectrum.bars(_SPECTRUM_WIDTH)}[/green]"
                )
            elif not state.loaded:
                spectrum_widget.update("")

    # -- buttons and inputs ---------------------------------------------

    @on(Button.Pressed, "#add")
    def add_pressed(self) -> None:
        self.submit_url()

    @on(Button.Pressed, "#pause")
    def pause_pressed(self) -> None:
        self.action_toggle_pause()

    @on(Button.Pressed, "#retry")
    def retry_pressed(self) -> None:
        self.action_retry_failed()

    @on(Button.Pressed, "#settings")
    def settings_pressed(self) -> None:
        self.action_settings()

    @on(Button.Pressed, "#play-toggle")
    def play_toggle_pressed(self) -> None:
        self.action_play_toggle()
        table = self._widget("#queue", DataTable)
        if table is not None:
            table.focus()

    @on(Button.Pressed, "#vol-down")
    def vol_down_pressed(self) -> None:
        self._player.volume(-5)

    @on(Button.Pressed, "#vol-up")
    def vol_up_pressed(self) -> None:
        self._player.volume(5)

    @on(Button.Pressed, "#find")
    def find_pressed(self) -> None:
        self.preview_url()

    @on(Input.Submitted, "#url")
    def url_submitted(self, event: Input.Submitted) -> None:
        self.submit_url(event.input)

    def preview_url(self, input_widget: Input | None = None) -> None:
        widget = input_widget or self.query_one("#url", Input)
        url = widget.value.strip()
        if not url:
            return
        widget.value = ""
        spinner = self.query_one("#searching", LoadingIndicator)
        spinner.display = True
        self.query_one("#tabs", TabbedContent).active = "search-pane"
        self._start_preview(url)

    def _start_preview(self, url: str) -> None:
        self._preview_token += 1
        self.preview_plan(url, self._preview_token)

    def submit_url(self, input_widget: Input | None = None) -> None:
        """Queue a URL only after its preview was shown for that same URL."""
        widget = input_widget or self.query_one("#url", Input)
        url = widget.value.strip()
        if not url:
            # Find clears the input after showing a preview.  Download (or
            # Enter in the now-empty box) should queue that visible preview
            # instead of silently doing nothing.
            if self._preview_url and self._preview_occurrences:
                self._queue_occurrences(self._preview_occurrences, self._preview_url)
            return
        widget.value = ""
        if url == self._preview_url and self._preview_occurrences:
            self._queue_occurrences(self._preview_occurrences, url)
            return
        spinner = self.query_one("#searching", LoadingIndicator)
        spinner.display = True
        self.query_one("#tabs", TabbedContent).active = "search-pane"
        self._start_preview(url)

    @work(thread=True, group="preview", exclusive=True)
    def preview_plan(self, url: str, token: int | None = None) -> None:
        if token is None:
            token = self._preview_token
        try:
            result = collect([url], platforms=self._platforms)
        except Exception as error:  # noqa: BLE001 - reported in the UI
            self.post_message(
                Previewed(url, [], [], [f"could not resolve: {error}"], token=token)
            )
            return
        occurrences: list[WantedOccurrence] = []
        rows: list[PreviewRow] = []
        failures = [
            f"{failure.url}: {failure.detail or failure.reason}"
            for failure in result.failures
        ]
        for item in result.items:
            item_occurrences = occurrences_for(item)
            occurrences.extend(item_occurrences)
            title = getattr(item.metadata, "title", None) or getattr(
                item.metadata, "name", item.native_id
            )
            detail = f"{item.platform} {item.kind} · {len(item_occurrences)} track(s)"
            rows.append(
                PreviewRow(
                    "item",
                    f"{title}",
                    getattr(item.metadata, "artist", "")
                    or getattr(item.metadata, "name", ""),
                    detail,
                )
            )
        collected = len(occurrences)
        cap = self._settings.limit
        if cap > 0:
            # Cap before enrichment: a 100-track playlist should cost three
            # Deezer lookups, not a hundred, when only three are wanted.
            occurrences = occurrences[:cap]
        if any(not occurrence.track.album for occurrence in occurrences):
            # Playlist entries arrive without an album; the public Deezer
            # lookup fills it so album packs stay pickable.  Best-effort.
            try:
                occurrences = enrich_occurrences(occurrences)
            except Exception:  # noqa: BLE001 - preview must still show rows
                pass
        rows.extend(self._preview_acquisitions(occurrences))
        note = ""
        if cap > 0 and collected > len(occurrences):
            note = (
                f"limit {cap}: previewing {len(occurrences)} of "
                f"{collected} track(s)"
            )
        self.post_message(Previewed(url, rows, occurrences, failures, note, token=token))

    def _preview_acquisitions(
        self, occurrences: list[WantedOccurrence]
    ) -> list[PreviewRow]:
        rows: list[PreviewRow] = []
        indexer = self._services.indexer
        quality = _quality(self._settings.quality)
        for acquisition_plan in plan(occurrences):
            acquisition = acquisition_plan.acquisition
            count = len(acquisition_plan.occurrences)
            rows.append(
                PreviewRow(
                    "acquisition",
                    acquisition.title,
                    acquisition.artist,
                    f"{acquisition.kind} · {count} occurrence(s)",
                )
            )
            if indexer is None:
                rows.append(
                    PreviewRow(
                        "unmatched",
                        acquisition.title,
                        acquisition.artist,
                        "indexer not configured",
                    )
                )
                continue
            releases, error = _search_releases(indexer, acquisition)
            selection: Selection = choose(
                releases,
                acquisition,
                quality,
                allow_lossy=self._settings.allow_lossy,
                allow_better=self._settings.allow_better,
                min_seeders=self._settings.min_seeders,
            )
            for entry in selection.rejected:
                rows.append(
                    PreviewRow(
                        "rejected",
                        entry.release.title,
                        entry.release.indexer or "",
                        entry.reason or "rejected",
                    )
                )
            if selection.selected:
                release = selection.selected[0].release
                seeders = (
                    "seeders unknown"
                    if release.seeders is None
                    else f"{release.seeders} seeders"
                )
                rows.append(
                    PreviewRow(
                        "selected",
                        release.title,
                        release.indexer or "",
                        f"{_release_spec(release)} · {seeders}",
                    )
                )
            else:
                reason = error or selection.reason or "no release found"
                rows.append(
                    PreviewRow(
                        "unmatched",
                        acquisition.title,
                        acquisition.artist,
                        reason,
                    )
                )
        return rows

    @on(Previewed)
    def previewed(self, event: Previewed) -> None:
        if not self._alive():
            return
        if event.token != self._preview_token:
            return
        self.query_one("#searching", LoadingIndicator).display = False
        table = self.query_one("#results", DataTable)
        table.clear()
        self._results.clear()
        self._preview_occurrences = event.occurrences
        self._preview_url = event.url
        self._highlight_result = None
        for index, row in enumerate(event.rows):
            key = f"preview:{index}"
            table.add_row(
                row.kind.title(),
                _literal(row.name),
                _literal(row.artist),
                _literal(row.detail),
                key=key,
            )
        for failure in event.failures:
            self.log_line(failure, error=True)
        if event.note:
            self.log_line(event.note)
        if event.occurrences:
            self.notify(
                f"preview: {len(event.occurrences)} occurrence(s)"
                " — Enter queues them"
            )
        else:
            self.notify("nothing resolved for that URL", severity="warning")

    @on(DataTable.RowSelected, "#results")
    def result_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        if key is None:
            return
        if key.startswith("preview:"):
            if self._preview_occurrences:
                self._queue_occurrences(self._preview_occurrences, "preview")
            return
        item = self._results.get(key)
        if item is not None:
            self._queue_result(item)

    def _queue_result(self, item: Track | Album) -> None:
        if isinstance(item, Track):
            self._queue_occurrences(
                occurrences_for(_track_item(item)), f"{item.artist} — {item.title}"
            )
            return
        self.resolve_album(item)

    @work(thread=True, group="resolve-album", exclusive=True)
    def resolve_album(self, album: Album) -> None:
        platform = album.platform or self._settings.metadata_platform
        adapter = self._platforms.get(platform)
        if adapter is None:
            self.post_message(Notice("error", f"no {platform} adapter"))
            return
        try:
            tracks = adapter.album_tracks(album.native_id or album.id)
        except Exception as error:  # noqa: BLE001 - reported in the UI
            self.post_message(
                Notice("error", f"could not read album {album.title}: {error}")
            )
            return
        self._queue_occurrences(
            occurrences_for(_album_item(album, tracks)),
            f"{album.artist} — {album.title}",
        )

    def _queue_occurrences(
        self, occurrences: list[WantedOccurrence], label: str
    ) -> None:
        queue = self._open_queue()
        try:
            report = queue.add_occurrences(occurrences)
        finally:
            queue.close()
        self.post_message(
            Ingested(len(report.added), len(report.skipped), label)
        )

    @on(Ingested)
    def ingested(self, event: Ingested) -> None:
        if not self._alive():
            return
        self._preview_occurrences = []
        self._preview_url = None
        self._load_queue()
        self._update_counts()
        if event.added:
            self.log_line(f"queued {event.added} occurrence(s) from {event.message}")
            self.notify(f"queued {event.added} occurrence(s)")
            if self._worker is not None:
                self._worker.kick()
        elif event.skipped:
            self.log_line(f"already queued: {event.skipped} occurrence(s)")

    # -- search ----------------------------------------------------------

    @on(Input.Submitted, "#search")
    def search_submitted(self, event: Input.Submitted) -> None:
        query = event.value.strip()
        if query:
            spinner = self.query_one("#searching", LoadingIndicator)
            spinner.display = True
            self.query_one("#tabs", TabbedContent).active = "search-pane"
            self.run_search(query, self._settings.metadata_platform)

    @work(thread=True, group="search", exclusive=True)
    def run_search(self, query: str, platform: str) -> None:
        adapter = self._platforms.get(platform)
        if adapter is None:
            self.post_message(Notice("error", f"no {platform} adapter"))
            return
        search_tracks = getattr(adapter, "search_tracks", None)
        search_albums = getattr(adapter, "search_albums", None)
        if not callable(search_tracks):
            self.post_message(
                Notice("error", f"{platform} public search is not available")
            )
            return
        try:
            tracks = list(search_tracks(query, 50))
            albums = (
                list(search_albums(query, 25)) if callable(search_albums) else []
            )
        except Exception as error:  # noqa: BLE001 - reported in the UI
            self.post_message(Notice("error", f"search failed: {error}"))
            return
        self.post_message(SearchResults(query, platform, tracks, albums))

    @on(SearchResults)
    def search_results(self, event: SearchResults) -> None:
        if not self._alive():
            return
        self.query_one("#searching", LoadingIndicator).display = False
        table = self.query_one("#results", DataTable)
        table.clear()
        self._results.clear()
        self._preview_occurrences = []
        self._preview_url = None
        for track in event.tracks:
            key = f"track:{track.platform or event.platform}:{track.native_id or track.id}"
            self._results[key] = track
            detail = track.album or ""
            table.add_row(
                "Track",
                _literal(track.title),
                _literal(track.artist),
                _literal(detail),
                key=key,
            )
        for album in event.albums:
            key = f"album:{album.platform or event.platform}:{album.native_id or album.id}"
            self._results[key] = album
            detail = (
                f"{album.tracks_count} tracks"
                if album.tracks_count is not None
                else "album"
            )
            table.add_row(
                "Album",
                _literal(album.title),
                _literal(album.artist),
                _literal(detail),
                key=key,
            )
        if not event.tracks and not event.albums:
            self.notify("no results")
        else:
            self.log_line(
                f"search on {event.platform}: {len(event.tracks)} track(s),"
                f" {len(event.albums)} album(s)"
            )
        self.query_one("#tabs", TabbedContent).active = "search-pane"

    @on(DataTable.CellHighlighted, "#results")
    def result_highlighted(self, event: DataTable.CellHighlighted) -> None:
        if not self._alive():
            return
        key = event.row_key.value or ""
        item = self._results.get(key)
        if item is not None:
            self._highlight_result = item
        elif key.startswith("preview:"):
            self._highlight_result = None

    # -- notices / selects ----------------------------------------------

    @on(Notice)
    def notice(self, event: Notice) -> None:
        if not self._alive():
            return
        spinner = self._widget("#searching", LoadingIndicator)
        if spinner is not None:
            spinner.display = False
        self.log_line(event.text, error=event.level == "error")
        if event.level == "error":
            self.notify(event.text, severity="error", markup=False)

    @on(Select.Changed, "#quality")
    def quality_changed(self, event: Select.Changed) -> None:
        if self._applying_settings:
            return
        value = event.value
        if not isinstance(value, str) or value not in _QUALITY_VALUES:
            return
        if value == self._settings.quality:
            # The Select echoes back the value apply_settings just wrote; its
            # Changed message arrives later, after _applying_settings is off.
            return
        self._settings.quality = value
        save_settings(self._settings)
        self.apply_settings(self._settings)
        self.log_line(f"quality ceiling: {value}")

    @on(Select.Changed, "#platform")
    def platform_changed(self, event: Select.Changed) -> None:
        if self._applying_settings:
            return
        value = event.value
        if not isinstance(value, str):
            return
        if value == self._settings.metadata_platform:
            # Ignore the Changed echo from apply_settings, like #quality.
            return
        self._settings.metadata_platform = value
        save_settings(self._settings)
        self.log_line(f"search platform: {value}")


def _search_releases(
    indexer, acquisition: Acquisition
) -> tuple[list[Release], str | None]:
    cache = CandidateCache()
    releases: list[Release] = []
    seen: set[str] = set()
    error: str | None = None
    for query in search_queries(acquisition):
        cached = cache.get(query)
        if cached is None:
            try:
                cached = tuple(indexer.search(query))
            except IndexerError as failure:
                error = f"indexer error: {failure}"
                continue
            except Exception as failure:  # noqa: BLE001 - indexer boundary
                error = f"indexer error: {type(failure).__name__}: {failure}"
                continue
            cache.put(query, cached)
        for release in cached:
            identity = release_identity(release)
            if identity in seen:
                continue
            seen.add(identity)
            releases.append(release)
    return releases, error


def _close(component) -> None:
    close = getattr(component, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - shutdown is best effort
            pass


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


class QuaverApp(App):
    TITLE = "Quaver"
    BINDINGS = [
        ("ctrl+c", "quit", "Quit"),
        ("ctrl+q", "quit", "Quit"),
    ]
    CSS = """
Screen {
    layout: vertical;
}
"""

    def __init__(
        self,
        settings: Settings | None = None,
        root: str | Path | None = None,
        *,
        platforms: Mapping[str, MetadataPlatform] | None = None,
        indexer=None,
        client=None,
        importer=None,
        import_options: ImportOptions | None = None,
        runner_factory=None,
        player=None,
        db_path: Path | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings if settings is not None else load_settings()
        self._root_arg = root
        self._platforms = platforms or _build_platforms()
        self._indexer_override = indexer
        self._client_override = client
        self._importer_override = importer
        self._import_options_override = import_options
        self._runner_factory = runner_factory
        self._player_override = player
        self._db_override = Path(db_path) if db_path is not None else None
        self._main: MainScreen | None = None
        self._root: Path | None = None
        self._exiting = threading.Event()

    # -- services --------------------------------------------------------

    def _quality(self) -> Quality:
        return _quality(self._settings.quality)

    def _naming(self, root: Path) -> Naming:
        return Naming(
            self._settings.dir_template,
            self._settings.file_template,
            root=root,
        )

    def build_services(self, settings: Settings | None = None) -> WorkerServices:
        settings = settings or self._settings
        root = Path(settings.download_dir).expanduser()
        naming = self._naming(root)
        quality = _quality(settings.quality)

        indexer = self._indexer_override
        if (
            indexer is None
            and settings.indexer_url.strip()
            and settings.indexer_api_key.strip()
        ):
            indexer = torznab_from_url(
                settings.indexer_url.strip(),
                settings.indexer_api_key.strip(),
                categories=indexer_categories(settings),
                timeout=settings.indexer_timeout,
            )

        client = self._client_override
        if client is None and settings.qbittorrent_url.strip() and (
            settings.qbittorrent_api_key.strip()
            or (
                settings.qbittorrent_username.strip()
                and settings.qbittorrent_password
            )
        ):
            client = QBittorrentClient(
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
        if indexer is not None and not isinstance(indexer, ParsedIndexer):
            indexer = ParsedIndexer(indexer)

        lyrics = LrcLib() if settings.lyrics else None
        options = self._import_options_override or ImportOptions(
            ceiling=quality,
            allow_better=settings.allow_better,
            naming=naming,
            lyrics=lyrics,
        )
        importer = self._importer_override or LibraryImporter(
            naming, lyrics=lyrics, options=options
        )
        torrent_root = (
            Path(settings.qbittorrent_save_path).expanduser()
            if settings.qbittorrent_save_path.strip()
            else Path(tempfile.gettempdir()) / "quaver-torrents"
        )
        return WorkerServices(
            indexer=indexer,
            client=client,
            importer=importer,
            import_options=options,
            quality=quality,
            allow_lossy=settings.allow_lossy,
            allow_better=settings.allow_better,
            min_seeders=settings.min_seeders,
            keep_torrents=settings.keep_torrents,
            torrent_root=torrent_root,
            runner_factory=self._runner_factory,
        )

    # -- lifecycle -------------------------------------------------------

    def on_mount(self) -> None:
        self.set_interval(0.5, self._tick)
        normalize_proxy_env()
        signal.signal(signal.SIGTERM, self._on_sigterm)
        self.enter_main()

    def _tick(self) -> None:
        if self._main is not None:
            self._main._refresh_player()

    def enter_main(self) -> None:
        root = Path(self._root_arg or self._settings.download_dir).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        self._root = root
        db_path = self._db_override or root / ".queue.sqlite3"
        self._main = MainScreen(
            self._settings,
            self._platforms,
            self.build_services(),
            services_factory=self.build_services,
            db_path=db_path,
            root=root,
            player=self._player_override,
            runner_factory=self._runner_factory,
        )
        self.push_screen(self._main)

    async def action_quit(self) -> None:
        self._cleanup()
        self.exit()

    def _cleanup(self) -> None:
        self._exiting.set()
        if self._main is not None:
            self._main.shutdown()
            self._main = None

    def _on_sigterm(self, signum, frame) -> None:
        self.exit()

    def on_unmount(self) -> None:
        try:
            self._cleanup()
        except Exception:  # noqa: BLE001 - teardown safety net
            pass

    @on(WorkerEventMessage)
    def worker_event(self, event: WorkerEventMessage) -> None:
        if self._main is not None:
            self._main.handle_worker_event(event.event)
