"""Background acquisition worker: drains queue v2 through AcquisitionRunner.

The worker owns its own :class:`SqliteQueue` connection (SQLite connections are
not shared across threads) and composes the torrent backend:

* the runner is :class:`~jukebox.torrent.AcquisitionRunner`;
* the indexer, torrent client and importer are injected, so tests and a future
  client can run the whole loop offline;
* :class:`RunControls` is the small control seam the UI uses to pause
  torrents, hold one occurrence, cancel an import between files and stop the
  thread safely.

No Qobuz login, stream or ``Engine`` object is reachable from here.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from textual.message import Message

from jukebox.domain import Quality, Release
from jukebox.queue import SqliteQueue
from jukebox.queue._model import Acquisition, State, WantedOccurrence
from jukebox.torrent import (
    AcquisitionRunner,
    ImportOptions,
    ProgressEvent,
    TorrentComplete,
    TorrentFailure,
    TorrentFailureReason,
    TorrentState,
)
from jukebox.torrent._planner import AcquisitionPlan, plan

from .indexer import ParsedIndexer

log = logging.getLogger(__name__)

PROGRESS_INTERVAL = 0.5
POLL_INTERVAL = 0.5


def _close(component: Any) -> None:
    """Best-effort close for a service bundle component."""
    close = getattr(component, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - retiring is best effort
            log.warning("could not close retired service %r", component)


#: States that mean "work still to do".  Failed/unmatched rows are retried
#: only through the explicit retry action, never in a hot loop.
_ACTIVE = frozenset(
    {
        State.PENDING,
        State.SEARCHING,
        State.DOWNLOADING,
        State.IMPORTING,
    }
)


class WorkerStopped(KeyboardInterrupt):
    """The UI asked the worker to stop; leaves the queue idempotent."""


@dataclass(slots=True)
class WorkerEvent:
    """One event for the UI thread.

    ``kind`` is ``runner`` (a backend :class:`ProgressEvent`), ``torrent``
    (continuous download progress), ``idle``, ``paused``, ``resumed``,
    ``stopped`` or ``error``.
    """

    kind: str
    progress: ProgressEvent | None = None
    acquisition: Acquisition | None = None
    occurrence: WantedOccurrence | None = None
    release: Release | None = None
    info_hash: str | None = None
    torrent_progress: float | None = None
    speed: int | None = None
    seeders: int | None = None
    text: str = ""


class WorkerEventMessage(Message):
    def __init__(self, event: WorkerEvent) -> None:
        super().__init__()
        self.event = event


# ---------------------------------------------------------------------------
# Control seam
# ---------------------------------------------------------------------------


class RunControls:
    """Thread-safe pause/hold/stop state shared by the UI and the worker.

    Holding an occurrence pauses the torrent of its acquisition.  A global
    pause pauses every active torrent and asks an in-flight import to stop
    before the next file.  Releasing either resumes the torrent; the queue row
    stays intact either way.
    """

    def __init__(
        self,
        held: Iterable[str] | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._sleep = sleep
        self._clock = clock
        self._held: dict[str, str | None] = {
            key: None for key in (held or ())
        }
        self._client: Any = None
        self._active_hash: str | None = None
        self._active_acquisition: str | None = None
        self._active_release: Release | None = None
        self._paused_hashes: set[str] = set()

    # -- stop ----------------------------------------------------------

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            # Stop must not resume torrents the user paused or held.  Clear
            # local tracking only; the client is owned by the worker thread.
            self._paused_hashes.clear()
        self._wake_import()

    def stopped(self) -> bool:
        return self._stop.is_set()

    def check_stop(self) -> None:
        if self._stop.is_set():
            raise WorkerStopped("worker stopped")

    # -- global pause --------------------------------------------------

    def pause_all(self) -> None:
        self._paused.set()

    def resume_all(self) -> None:
        self._paused.clear()

    def is_paused(self) -> bool:
        return self._paused.is_set()

    # -- per-occurrence hold -------------------------------------------

    def hold(self, occurrence_key: str, acquisition_id: str | None = None) -> None:
        with self._lock:
            self._held[occurrence_key] = acquisition_id

    def release(self, occurrence_key: str) -> None:
        with self._lock:
            self._held.pop(occurrence_key, None)

    def held(self) -> set[str]:
        with self._lock:
            return set(self._held)

    def is_held_occurrence(self, occurrence_key: str) -> bool:
        with self._lock:
            return occurrence_key in self._held

    def is_held_acquisition(self, acquisition_id: str | None) -> bool:
        if acquisition_id is None:
            return False
        with self._lock:
            return any(
                owner == acquisition_id for owner in self._held.values()
            )

    # -- active torrent ------------------------------------------------

    def set_client(self, client: Any) -> None:
        with self._lock:
            self._client = client

    def set_active(
        self,
        acquisition: Acquisition | None,
        release: Release | None = None,
    ) -> None:
        resume_hash: str | None = None
        with self._lock:
            if self._active_hash and acquisition is not None:
                if acquisition.id != self._active_acquisition:
                    if (
                        self._active_hash in self._paused_hashes
                        and not self._should_pause_locked(self._active_hash)
                    ):
                        resume_hash = self._active_hash
                    self._active_hash = None
            self._active_acquisition = (
                None if acquisition is None else acquisition.id
            )
            if release is not None:
                self._active_release = release
        if resume_hash is not None:
            self._resume_hash_if_needed(resume_hash)

    def set_torrent(self, info_hash: str | None) -> None:
        resume_hash: str | None = None
        with self._lock:
            if self._active_hash and self._active_hash != info_hash:
                if (
                    self._active_hash in self._paused_hashes
                    and not self._should_pause_locked(self._active_hash)
                ):
                    resume_hash = self._active_hash
            self._active_hash = info_hash
        if resume_hash is not None:
            self._resume_hash_if_needed(resume_hash)

    def release_active(self) -> None:
        resume_hash: str | None = None
        with self._lock:
            if (
                self._active_hash
                and self._active_hash in self._paused_hashes
                and not self._should_pause_locked(self._active_hash)
            ):
                resume_hash = self._active_hash
            self._active_hash = None
            self._active_acquisition = None
            self._active_release = None
        if resume_hash is not None:
            self._resume_hash_if_needed(resume_hash)

    def sync_torrent(self, info_hash: str) -> None:
        """Pause or resume ``info_hash`` to match the current controls.

        Called from the worker thread while it polls a torrent.  Client calls
        happen outside the state lock so UI actions can never block on HTTP.
        """
        with self._lock:
            want_pause = self._should_pause_locked(info_hash)
        if want_pause:
            self._pause_hash_if_needed(info_hash)
        else:
            self._resume_hash_if_needed(info_hash)

    def should_pause(self, info_hash: str | None = None) -> bool:
        with self._lock:
            return self._should_pause_locked(info_hash)

    def cancel_import(self) -> bool:
        """True between files when this acquisition's hold/pause/stop applies.

        A hold loaded from the sidecar store after a restart has no owner yet.
        It keeps its occurrence out of planning, but it must not be read as a
        hold on whichever acquisition happens to be active: that would cancel
        every import in the queue.
        """
        with self._lock:
            if self._stop.is_set() or self._paused.is_set():
                return True
            return self.is_held_acquisition(self._active_acquisition)

    def _should_pause_locked(self, info_hash: str | None) -> bool:
        if self._stop.is_set() or self._paused.is_set():
            return True
        if self.is_held_acquisition(self._active_acquisition):
            return True
        return False

    def _pause_hash_if_needed(self, info_hash: str) -> None:
        with self._lock:
            if not self._should_pause_locked(info_hash):
                return
            if info_hash in self._paused_hashes:
                return
            client = self._client
            if client is None:
                return
            # Remember the intent before releasing the lock so the next poll
            # does not send a duplicate pause, but never hold the lock across
            # blocking client I/O.
            self._paused_hashes.add(info_hash)
        try:
            client.pause(info_hash)
        except Exception:  # noqa: BLE001 - pause is advisory
            log.warning("could not pause torrent %s", info_hash)

    def _resume_hash_if_needed(self, info_hash: str) -> None:
        with self._lock:
            if info_hash not in self._paused_hashes:
                return
            if self._should_pause_locked(info_hash):
                return
            client = self._client
            self._paused_hashes.discard(info_hash)
        if client is None:
            return
        try:
            client.resume(info_hash)
        except Exception:  # noqa: BLE001 - resume is advisory
            log.warning("could not resume torrent %s", info_hash)

    def _cancel_import_locked(self) -> None:
        # The importer's cancel callback observes the same state; no event is
        # needed, and no state is mutated here.  Kept as a named seam so the
        # intent of each control path is explicit.
        return None

    def _wake_import(self) -> None:
        return None


# ---------------------------------------------------------------------------
# Controlled wrappers around the real client/importer
# ---------------------------------------------------------------------------


class ControlledClient:
    """A torrent client that reports progress and honours controls.

    ``wait`` is the TUI's watch loop: it polls ``status`` so it can pause and
    resume the torrent, emit download speed/seeders/progress, and notice a
    stop request.  The actual protocol calls still go to the injected client.
    """

    def __init__(
        self,
        inner: Any,
        controls: RunControls,
        report: Callable[[Any], None],
        *,
        poll_interval: float = PROGRESS_INTERVAL,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.inner = inner
        self._controls = controls
        self._report = report
        self._poll_interval = poll_interval
        self._sleep = sleep
        self._clock = clock
        controls.set_client(self)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def add(self, source: Any, **kwargs: Any) -> Any:
        handle = self.inner.add(source, **kwargs)
        info_hash = getattr(handle, "info_hash", None)
        if info_hash:
            self._controls.set_torrent(str(info_hash))
        return handle

    def wait(
        self,
        info_hash: str,
        *,
        timeout: float | None = None,
        poll_interval: float | None = None,
        stall_timeout: float | None = None,
    ) -> TorrentComplete | TorrentFailure:
        self._controls.set_torrent(info_hash)
        interval = self._poll_interval if poll_interval is None else poll_interval
        # Mirror QBittorrentClient.wait: an unset argument means the value the
        # client was configured with.  The runner calls wait() bare, so without
        # this the Settings stall/completion timeouts never applied in the TUI.
        config = getattr(self.inner, "_config", None)
        if timeout is None:
            timeout = getattr(config, "completion_timeout", None)
        limit = 3600.0 if timeout is None else timeout
        if stall_timeout is None:
            stall_timeout = getattr(config, "stall_timeout", None)
        started = self._clock()
        last_progress = -1.0
        last_change = started
        status: Any = None

        while True:
            self._controls.check_stop()
            status = self.inner.status(info_hash)
            if status is not None:
                self._controls.sync_torrent(info_hash)
                self._report(status)
                now = self._clock()
                if status.state is TorrentState.ERROR:
                    return TorrentFailure(
                        info_hash=info_hash,
                        reason=TorrentFailureReason.ERROR,
                        message=f"torrent failed: {status.error or 'qBittorrent error'}",
                        state=status.state,
                        error=status.error,
                    )
                if status.state is TorrentState.MISSING_FILES:
                    return TorrentFailure(
                        info_hash=info_hash,
                        reason=TorrentFailureReason.MISSING_FILES,
                        message=(
                            "torrent failed:"
                            f" {status.error or 'data files are missing'}"
                        ),
                        state=status.state,
                        error=status.error,
                    )
                if status.is_complete:
                    return TorrentComplete(
                        info_hash=info_hash,
                        content_path=status.content_path,
                        save_path=status.save_path,
                        name=status.name,
                        files=tuple(self.inner.files(info_hash)),
                        status=status,
                    )
                if status.progress > last_progress:
                    last_progress = status.progress
                    last_change = now
                if self._controls.should_pause(info_hash):
                    # A paused torrent must not trip a stall/timeout timer.
                    started = now
                    last_change = now
                elif (
                    stall_timeout is not None
                    and stall_timeout > 0
                    and status.state
                    in (TorrentState.DOWNLOADING, TorrentState.STALLED)
                    and now - last_change >= stall_timeout
                ):
                    return TorrentFailure(
                        info_hash=info_hash,
                        reason=TorrentFailureReason.STALLED,
                        message=(
                            "torrent made no progress for"
                            f" {stall_timeout:g} seconds"
                        ),
                        state=status.state,
                        error=status.error,
                    )

            if self._clock() - started >= limit:
                return TorrentFailure(
                    info_hash=info_hash,
                    reason=TorrentFailureReason.TIMEOUT,
                    message=(
                        f"timed out after {limit:g} seconds waiting for"
                        " torrent completion"
                    ),
                    state=None if status is None else status.state,
                )
            self._sleep(interval)

    def pause(self, info_hash: str) -> None:
        self.inner.pause(info_hash)

    def resume(self, info_hash: str) -> None:
        self.inner.resume(info_hash)


class ControlledImporter:
    """Inject the UI's cancel callback into the importer's file loop."""

    def __init__(
        self,
        inner: Any,
        options: ImportOptions,
        controls: RunControls,
    ) -> None:
        self.inner = inner
        self._options = options
        self._controls = controls

    def import_torrent(
        self,
        complete: Any,
        occurrences: Sequence[WantedOccurrence],
        **_: Any,
    ) -> Any:
        options = replace(self._options, cancel=self._controls.cancel_import)
        if hasattr(self.inner, "import_completed"):
            return self.inner.import_completed(
                complete,
                occurrences=list(occurrences),
                options=options,
            )
        return self.inner.import_torrent(complete, occurrences)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


RunnerFactory = Callable[[Any, Any, Any, Any, Any, Any], Any]


@dataclass(slots=True)
class WorkerServices:
    """The pieces a worker needs; replaced wholesale on a settings change."""

    indexer: Any
    client: Any
    importer: Any
    import_options: ImportOptions
    quality: Quality = Quality.HIRES_192
    allow_lossy: bool = False
    allow_better: bool = False
    min_seeders: int = 1
    keep_torrents: bool = False
    torrent_root: Path | None = None
    runner_factory: RunnerFactory | None = None


class AcquisitionWorker(threading.Thread):
    """Drain pending queue-v2 occurrences one acquisition at a time."""

    def __init__(
        self,
        app: Any,
        db_path: Path,
        services: WorkerServices,
        *,
        controls: RunControls | None = None,
        poll_interval: float = POLL_INTERVAL,
        runner_factory: RunnerFactory | None = None,
    ) -> None:
        super().__init__(daemon=True, name="quaver-acquire")
        self._app = app
        self._db_path = Path(db_path)
        self._services = services
        self._runner_factory = runner_factory or services.runner_factory
        self._controls = controls or RunControls()
        self._poll_interval = poll_interval
        self._wake = threading.Event()
        self._reconfigure = threading.Lock()
        self._retired: list[WorkerServices] = []
        self._busy = False
        self._idle_reported = False

    # -- UI controls ---------------------------------------------------

    @property
    def controls(self) -> RunControls:
        return self._controls

    def kick(self) -> None:
        self._wake.set()

    def pause(self) -> None:
        self._controls.pause_all()
        self._emit(WorkerEvent("paused", text="downloads paused"))

    def resume(self) -> None:
        self._controls.resume_all()
        self._emit(WorkerEvent("resumed", text="downloads resumed"))
        self._wake.set()

    def stop(self) -> None:
        self._controls.stop()
        self._wake.set()

    def is_paused(self) -> bool:
        return self._controls.is_paused()

    def reconfigure(self, services: WorkerServices) -> None:
        close_now = False
        with self._reconfigure:
            previous = self._services
            self._services = services
            self._runner_factory = services.runner_factory
            if previous is not None and previous is not services:
                self._retired.append(previous)
                # A running cycle still holds the old client; retire it after
                # that cycle releases the active torrent.  An idle worker can
                # close it immediately.
                close_now = not self._busy
        if close_now:
            self._close_retired()
        self._emit(WorkerEvent("idle", text="settings reloaded"))
        self._wake.set()

    def hold(self, occurrence_key: str, acquisition_id: str | None) -> None:
        self._controls.hold(occurrence_key, acquisition_id)
        self._wake.set()

    def release(self, occurrence_key: str) -> None:
        self._controls.release(occurrence_key)
        self._wake.set()

    def _close_retired(self) -> None:
        """Close service bundles the worker no longer uses, exactly once.

        A retired bundle may share an object with the current one (the same
        injected indexer, for instance); such an object stays open.
        """
        with self._reconfigure:
            retired = self._retired
            current = self._services
            self._retired = []
        keep = () if current is None else (current.indexer, current.client)
        for services in retired:
            if services is current:
                continue
            for component in (services.indexer, services.client):
                if component is None:
                    continue
                if any(component is held for held in keep):
                    continue
                _close(component)

    # -- loop ----------------------------------------------------------

    def run(self) -> None:
        queue = SqliteQueue(self._db_path)
        try:
            while not self._controls.stopped():
                if self._controls.is_paused():
                    self._emit(WorkerEvent("paused"))
                    self._wait_for_wake()
                    continue
                try:
                    worked = self._cycle(queue)
                except WorkerStopped:
                    break
                except KeyboardInterrupt:
                    # Includes ImportCancelled: a hold/pause stopped an
                    # in-flight import between files.  Rows already written
                    # stay imported and are skipped on the next run.
                    if self._controls.stopped():
                        break
                    self._controls.release_active()
                    self._emit(WorkerEvent("idle", text="import paused"))
                    self._wait_for_wake()
                    continue
                except Exception as error:  # noqa: BLE001 - one cycle must not kill the UI
                    log.exception("acquisition cycle failed")
                    self._emit(
                        WorkerEvent(
                            "error",
                            text=f"{type(error).__name__}: {error}",
                        )
                    )
                    self._wait_for_wake()
                    continue
                if not worked:
                    if not self._idle_reported:
                        self._emit(WorkerEvent("idle"))
                        self._idle_reported = True
                    self._wait_for_wake()
                else:
                    self._idle_reported = False
        finally:
            self._controls.release_active()
            queue.close()
            with self._reconfigure:
                self._busy = False
            self._close_retired()
            self._emit(WorkerEvent("stopped"))

    def _cycle(self, queue: SqliteQueue) -> bool:
        with self._reconfigure:
            self._busy = True
        try:
            return self._cycle_once(queue)
        finally:
            with self._reconfigure:
                self._busy = False
            self._close_retired()

    def _cycle_once(self, queue: SqliteQueue) -> bool:
        occurrences = [
            occurrence
            for occurrence in queue.occurrences()
            if occurrence.status in _ACTIVE
            and not self._controls.is_held_occurrence(occurrence.key)
        ]
        if not occurrences:
            return False

        plans = plan(occurrences)
        if not plans:
            return False

        with self._reconfigure:
            services = self._services
        if (
            services.indexer is None
            or services.client is None
            or services.importer is None
        ):
            self._emit(
                WorkerEvent(
                    "error",
                    text="configure the indexer and qBittorrent in Settings",
                )
            )
            return False
        indexer = services.indexer
        if indexer is not None and not isinstance(indexer, ParsedIndexer):
            indexer = ParsedIndexer(indexer)
        controlled_client = ControlledClient(
            services.client,
            self._controls,
            self._torrent_progress,
        )
        importer = ControlledImporter(
            services.importer,
            services.import_options,
            self._controls,
        )

        def progress(event: ProgressEvent) -> None:
            self._on_progress(event)

        if self._runner_factory is not None:
            runner = self._runner_factory(
                queue,
                indexer,
                controlled_client,
                importer,
                progress,
                services,
            )
        else:
            runner = self._default_runner(
                queue, services, indexer, controlled_client, importer, progress
            )
        try:
            runner.run(plans)
        finally:
            self._controls.release_active()
        return True

    def _default_runner(
        self,
        queue: SqliteQueue,
        services: WorkerServices,
        indexer: Any,
        client: Any,
        importer: Any,
        progress: Callable[[ProgressEvent], None],
    ) -> AcquisitionRunner:
        from jukebox.torrent import choose

        return AcquisitionRunner(
            indexer,
            choose,
            client,
            importer,
            queue,
            progress=progress,
            quality=services.quality,
            allow_lossy=services.allow_lossy,
            allow_better=services.allow_better,
            min_seeders=services.min_seeders,
            keep_torrents=services.keep_torrents,
            download_root=services.torrent_root,
            # The TUI's pause/resume controls and the "active torrent" bar
            # assume exactly one acquisition at a time.  The CLI opts into
            # parallel acquisitions; the TUI waits for a multi-active UI.
            max_parallel=1,
        )

    # -- event plumbing ------------------------------------------------

    def _on_progress(self, event: ProgressEvent) -> None:
        if event.kind == "selected" and event.acquisition is not None:
            self._controls.set_active(event.acquisition, event.release)
        self._emit(WorkerEvent("runner", progress=event))

    def _torrent_progress(self, status: Any) -> None:
        self._emit(
            WorkerEvent(
                "torrent",
                info_hash=getattr(status, "info_hash", None),
                torrent_progress=getattr(status, "progress", None),
                speed=getattr(status, "download_speed", None),
                seeders=getattr(
                    status,
                    "swarm_seeds",
                    getattr(status, "seeds", None),
                ),
                text=getattr(status, "name", "") or "",
            )
        )

    def _emit(self, event: WorkerEvent) -> None:
        self._app.post_message(WorkerEventMessage(event))

    def _wait_for_wake(self) -> None:
        while not self._controls.stopped():
            if self._controls.is_paused():
                if self._wake.wait(self._poll_interval):
                    self._wake.clear()
                    return
                continue
            if self._wake.wait(self._poll_interval):
                self._wake.clear()
                return
            return


def pending_plans(queue: SqliteQueue, controls: RunControls) -> list[AcquisitionPlan]:
    """Test/helper: plans for every active, unheld occurrence."""
    occurrences = [
        occurrence
        for occurrence in queue.occurrences()
        if occurrence.status in _ACTIVE
        and not controls.is_held_occurrence(occurrence.key)
    ]
    return plan(occurrences)


def retry_occurrences(queue: SqliteQueue, keys: Iterable[str] | None = None) -> int:
    """Move failed/unmatched rows (or the named keys) back to pending."""
    rows = queue.occurrences()
    wanted = set(keys) if keys is not None else None
    count = 0
    touched: set[str] = set()
    for occurrence in rows:
        if occurrence.status not in (State.FAILED, State.UNMATCHED):
            continue
        if wanted is not None and occurrence.key not in wanted:
            continue
        queue.set_occurrence_status(occurrence.key, State.PENDING, reason=None)
        if occurrence.acquisition_id:
            touched.add(occurrence.acquisition_id)
        count += 1
    for acquisition_id in touched:
        try:
            queue.set_acquisition_state(
                acquisition_id, State.PENDING, reason=None
            )
            # A retry means "give the releases another chance": stale failed
            # candidates would otherwise be skipped by the exhaustion gate.
            queue.clear_candidates(acquisition_id)
            queue.select_release(acquisition_id, None)
        except KeyError:
            pass
    return count
