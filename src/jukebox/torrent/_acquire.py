"""Orchestrate searching, downloading and importing acquisitions.

:class:`AcquisitionRunner` is the loop that turns planned acquisitions into
completed wanted occurrences.  It owns no filename or tagging logic: the
:class:`Importer` protocol (implemented by ticket 12) maps torrent contents to
wanted occurrences and writes library files.  Network effects stay in the
indexer, the torrent client and the importer.

The loop, per acquisition:

1. load or create the acquisition row;
2. reattach to a persisted torrent hash (resume) instead of re-adding it;
3. generate queries and search, caching answers per normalized query;
4. select a release, recording every rejected candidate and its reason;
5. preflight free space;
6. add the torrent with a per-hash save path and persist the hash *before*
   waiting;
7. wait, import the wanted files and mark those occurrences complete;
8. leave occurrences a partial pack did not contain pending and try the next
   candidate;
9. remove torrent + data by default, or leave it seeding with
   ``keep_torrents``.

Failures are local to an acquisition: one bad album never aborts the rest.
Five consecutive hard failures stop the run, leaving unprocessed queue rows
pending.
"""

from __future__ import annotations

import inspect
import logging
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from jukebox.domain import Quality, Release
from jukebox.queue import Queue
from jukebox.queue._model import (
    Acquisition,
    Candidate,
    State,
    TorrentRecord,
    WantedOccurrence,
    release_identity,
)
from jukebox.torrent._indexer import IndexerError
from jukebox.torrent._match import (
    REASON_NO_RELEASE,
    CandidateCache,
    Selection,
    choose,
    search_queries,
)
from jukebox.torrent._planner import AcquisitionPlan, plan
from jukebox.torrent._qbittorrent import (
    TorrentComplete,
    TorrentFailure,
    TorrentFailureReason,
    TorrentSource,
    info_hash_from_magnet,
    normalize_info_hash,
)

log = logging.getLogger(__name__)

#: Five consecutive hard failures stop the run, mirroring the streaming CLI.
MAX_CONSECUTIVE_FAILURES = 5

#: Upper bound on concurrent acquisitions.  qBittorrent's own "maximum active
#: downloads" setting is the real ceiling; past a handful of torrents extra
#: workers only contend for the same swarm, disk and connection pool.
MAX_PARALLEL = 16

#: Taxonomy strings owned by ticket 09/11.  Keeping them here as constants
#: makes the progress queue and CLI output agree without importing prose.
REASON_INDEXER = "indexer error"
REASON_DOWNLOAD = "download failed"
REASON_IMPORT = "import failed"
REASON_NO_SPACE = "not enough free disk space"


class ImportedTrack:
    """One library file produced by the importer for a wanted occurrence."""

    __slots__ = ("key", "path", "quality")

    def __init__(
        self,
        key: str,
        path: str | Path,
        quality: Quality | int | None = None,
    ) -> None:
        self.key = key
        self.path = str(path)
        self.quality = None if quality is None else Quality(quality)

    def __repr__(self) -> str:
        return (
            f"ImportedTrack(key={self.key!r}, path={self.path!r},"
            f" quality={self.quality!r})"
        )

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, ImportedTrack)
            and (self.key, self.path, self.quality)
            == (other.key, other.path, other.quality)
        )


@dataclass(frozen=True, slots=True)
class ImportResult:
    """What the importer did with one completed torrent.

    ``imported`` names the completed occurrences and their library paths;
    ``missing`` and ``failed`` name keys the torrent did not satisfy.  Missing
    occurrences stay pending so the runner can try the next candidate.
    """

    imported: tuple[ImportedTrack, ...] = ()
    missing: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    reason: str | None = None

    @property
    def complete(self) -> bool:
        return bool(self.imported) and not self.missing and not self.failed

    @property
    def imported_keys(self) -> set[str]:
        return {item.key for item in self.imported}


@runtime_checkable
class Importer(Protocol):
    """The slice of ticket 12 the orchestrator depends on."""

    def import_torrent(
        self,
        complete: TorrentComplete,
        occurrences: Sequence[WantedOccurrence],
        *,
        quality: Quality,
        allow_better: bool = False,
    ) -> ImportResult: ...


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """One progress notification, rich enough for the CLI and TUI.

    ``kind`` is one of ``searching``, ``selected``, ``downloading``,
    ``importing``, ``done``, ``unmatched`` or ``failed``.  ``progress`` is a
    fraction in ``[0, 1]`` and ``speed`` is bytes/second when the client
    reports it.
    """

    kind: str
    acquisition: Acquisition | None = None
    occurrence: WantedOccurrence | None = None
    release: Release | None = None
    reason: str | None = None
    message: str | None = None
    progress: float | None = None
    speed: int | None = None
    state: str | None = None
    path: str | None = None
    quality: Quality | None = None
    indexer: str | None = None

    @property
    def event(self) -> str:
        return self.kind

    @property
    def type(self) -> str:
        return self.kind

    @property
    def percent(self) -> float | None:
        return None if self.progress is None else self.progress * 100.0

    @property
    def title(self) -> str | None:
        if self.occurrence is not None:
            return self.occurrence.track.title
        if self.acquisition is not None:
            return self.acquisition.title
        return None

    @property
    def artist(self) -> str | None:
        if self.occurrence is not None:
            return self.occurrence.track.artist
        if self.acquisition is not None:
            return self.acquisition.artist
        return None

    @property
    def album(self) -> str | None:
        if self.acquisition is not None:
            return self.acquisition.album
        return None

    @property
    def current_release(self) -> Release | None:
        return self.release


@dataclass(frozen=True, slots=True)
class RunReport:
    """Outcome of one :meth:`AcquisitionRunner.run` call."""

    plans: tuple[AcquisitionPlan, ...] = ()
    completed: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    stopped: bool = False
    reason: str | None = None

    @property
    def planned(self) -> int:
        return len(self.plans)

    @property
    def complete_count(self) -> int:
        return len(self.completed)

    @property
    def unmatched_count(self) -> int:
        return len(self.unmatched)

    @property
    def failed_count(self) -> int:
        return len(self.failed)


@dataclass(frozen=True, slots=True)
class _SearchResult:
    selection: Selection
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _DownloadResult:
    complete: TorrentComplete | None = None
    info_hash: str | None = None
    save_path: Path | None = None
    reason: str | None = None
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.complete is not None


@dataclass(frozen=True, slots=True)
class _ImportOutcome:
    imported: tuple[WantedOccurrence, ...] = ()
    remaining: tuple[WantedOccurrence, ...] = ()
    reason: str | None = None
    hard: bool = False


@dataclass(frozen=True, slots=True)
class _PlanOutcome:
    completed: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    hard: bool = False
    state: State = State.COMPLETE
    reason: str | None = None


class AcquisitionRunner:
    """The acquisition loop described in ticket 11."""

    def __init__(
        self,
        indexer: Any,
        selector: Any,
        client: Any,
        importer: Importer,
        queue: Queue,
        progress: Callable[[ProgressEvent], None] | None = None,
        *,
        quality: Quality | int = Quality.HIRES_192,
        allow_lossy: bool = False,
        allow_better: bool = False,
        min_seeders: int = 1,
        max_parallel: int = 1,
        keep_torrents: bool = False,
        limit: int | None = None,
        download_root: str | Path | None = None,
        save_root: str | Path | None = None,
        save_path: str | Path | None = None,
        import_root: str | Path | None = None,
        import_path: str | Path | None = None,
        free_space: Callable[[Path], int | None] | int | None = None,
        free_bytes: int | None = None,
        max_attempts: int = 2,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if int(max_parallel) < 1:
            raise ValueError("max_parallel must be at least 1")
        if int(max_parallel) > MAX_PARALLEL:
            raise ValueError(f"max_parallel must be at most {MAX_PARALLEL}")
        if int(max_attempts) < 1:
            raise ValueError("max_attempts must be at least 1")
        self.indexer = indexer
        self.selector = selector
        self.client = client
        self.importer = importer
        self.queue = queue
        self.progress = progress
        self.quality = Quality(quality)
        self.allow_lossy = allow_lossy
        self.allow_better = allow_better
        self.min_seeders = min_seeders
        # The default stays serial for programmatic callers and the TUI; the
        # CLI opts into several acquisitions at once.  Album packs already
        # saturate one swarm, but a mixed queue benefits from overlapping a
        # stalled torrent with another, and from importing while the next
        # release downloads.
        self.max_parallel = int(max_parallel)
        self.keep_torrents = keep_torrents
        self.limit = limit
        self.max_attempts = int(max_attempts)
        self.max_consecutive_failures = int(max_consecutive_failures)
        self._sleep = sleep
        self._free_space = free_space if free_space is not None else free_bytes
        self._download_root = Path(
            download_root
            or save_root
            or save_path
            or Path(tempfile.gettempdir()) / "jukebox"
        )
        self._import_root = Path(import_root or import_path) if (import_root or import_path) else None
        self._cache = CandidateCache()
        self._cache_lock = threading.Lock()
        self._emit_lock = threading.RLock()
        self._space_lock = threading.Lock()
        self._import_lock = threading.Lock()
        self._release_locks: dict[str, threading.Lock] = {}
        self._release_locks_guard = threading.Lock()
        self._reserved_bytes = 0
        self._consecutive_failures = 0
        self._stopped = False

    # -- public API ------------------------------------------------------
    def run(
        self,
        occurrences: Iterable[WantedOccurrence] | Iterable[AcquisitionPlan] | None = None,
        *,
        limit: int | None = None,
    ) -> RunReport:
        """Plan (or accept existing plans) and acquire everything possible.

        With no argument the queue's pending rows are drained.  A caller may
        pass raw occurrences (``limit`` then applies) or ready-made
        :class:`AcquisitionPlan` values for a dry-run/CLI preview.
        """

        source = list(self.queue.occurrences()) if occurrences is None else list(occurrences)
        if source and all(isinstance(item, AcquisitionPlan) for item in source):
            plans = list(source)  # type: ignore[arg-type]
        else:
            plans = plan(
                source,  # type: ignore[arg-type]
                self.limit if limit is None else limit,
            )

        self._consecutive_failures = 0
        self._stopped = False
        # A runner is normally used once, but a leaked reservation from an
        # aborted call must not make the next run believe the disk is full.
        with self._space_lock:
            self._reserved_bytes = 0
        if self.max_parallel <= 1 or len(plans) <= 1:
            return self._run_serial(plans)
        return self._run_parallel(plans)

    def _run_serial(self, plans: list[AcquisitionPlan]) -> RunReport:
        outcomes: list[_PlanOutcome | None] = [None] * len(plans)
        stop_reason: str | None = None
        for index, item in enumerate(plans):
            if self._stopped:
                break
            outcome = self._execute_plan(item)
            outcomes[index] = outcome
            stop_reason = self._absorb_outcome(outcome, stop_reason)
        return self._report(plans, outcomes, stop_reason)

    def _run_parallel(self, plans: list[AcquisitionPlan]) -> RunReport:
        total = len(plans)
        workers = min(self.max_parallel, total)
        outcomes: list[_PlanOutcome | None] = [None] * total
        stop_reason: str | None = None
        next_index = 0

        def submit_until_full(
            pool: ThreadPoolExecutor, futures: dict[Future[_PlanOutcome], int]
        ) -> None:
            nonlocal next_index
            while (
                next_index < total
                and len(futures) < workers
                and not self._stopped
            ):
                futures[pool.submit(self._execute_plan, plans[next_index])] = (
                    next_index
                )
                next_index += 1

        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="jukebox-acquire"
        ) as pool:
            futures: dict[Future[_PlanOutcome], int] = {}
            submit_until_full(pool, futures)

            while futures:
                done, _ = wait(tuple(futures), return_when=FIRST_COMPLETED)
                # A batch of completions is unordered; process it in plan
                # order so the breaker and the report stay reproducible.
                for future in sorted(done, key=lambda item: futures[item]):
                    index = futures.pop(future)
                    outcome = future.result()
                    outcomes[index] = outcome
                    stop_reason = self._absorb_outcome(outcome, stop_reason)
                submit_until_full(pool, futures)

        return self._report(plans, outcomes, stop_reason)

    def _absorb_outcome(
        self, outcome: _PlanOutcome, stop_reason: str | None
    ) -> str | None:
        if outcome.hard:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.max_consecutive_failures:
                self._stopped = True
                stop_reason = (
                    f"{self._consecutive_failures} consecutive hard failures"
                )
        else:
            self._consecutive_failures = 0
        return stop_reason

    def _report(
        self,
        plans: Sequence[AcquisitionPlan],
        outcomes: Sequence[_PlanOutcome | None],
        stop_reason: str | None,
    ) -> RunReport:
        completed: list[str] = []
        unmatched: list[str] = []
        failed: list[str] = []
        for outcome in outcomes:
            if outcome is None:
                continue
            completed.extend(outcome.completed)
            unmatched.extend(outcome.unmatched)
            failed.extend(outcome.failed)
        return RunReport(
            plans=tuple(plans),
            completed=tuple(completed),
            unmatched=tuple(unmatched),
            failed=tuple(failed),
            stopped=self._stopped,
            reason=stop_reason,
        )

    def _execute_plan(self, item: AcquisitionPlan) -> _PlanOutcome:
        """Run one plan, converting any unexpected error into a failure.

        A programming error should still be visible in the log, but a single
        acquisition failure must never corrupt the rest of the queue or kill a
        worker thread.
        """

        try:
            acquisition = self._ensure_rows(item)
        except Exception as error:  # noqa: BLE001 - one plan must not abort the run
            log.exception("preparing acquisition %s failed", item.id)
            return self._failed_plan(item, acquisition=None, error=error)

        try:
            return self._acquire(item, acquisition)
        except Exception as error:  # noqa: BLE001 - one plan must not abort the run
            log.exception("acquisition %s failed unexpectedly", item.id)
            return self._failed_plan(item, acquisition=acquisition, error=error)

    def _failed_plan(
        self,
        item: AcquisitionPlan,
        *,
        acquisition: Acquisition | None,
        error: BaseException,
    ) -> _PlanOutcome:
        reason = f"{REASON_DOWNLOAD}: {type(error).__name__}: {error}"
        try:
            self._finish_remaining(
                item,
                acquisition or item.acquisition,
                list(item.occurrences),
                reason,
                hard=True,
            )
        except Exception:  # noqa: BLE001 - reporting a failure must not raise
            log.exception("could not record failure for acquisition %s", item.id)
        return _PlanOutcome(
            failed=tuple(occurrence.key for occurrence in item.occurrences),
            hard=True,
            state=State.FAILED,
            reason=reason,
        )

    # -- setup -----------------------------------------------------------
    def _ensure_rows(self, item: AcquisitionPlan) -> Acquisition:
        acquisition = self.queue.acquisition(item.acquisition.id)
        if acquisition is None:
            acquisition = self.queue.upsert_acquisition(item.acquisition)
        else:
            # The planner may have decided the group is a track acquisition
            # even though the queue row was first created as an album (a
            # single playlist entry with album metadata).  Refresh the
            # descriptive fields without losing state/attempts/selected.
            refreshed = replace(
                acquisition,
                kind=item.acquisition.kind,
                title=item.acquisition.title,
                artist=item.acquisition.artist,
                album=item.acquisition.album,
                year=item.acquisition.year,
                platform=item.acquisition.platform,
                native_id=item.acquisition.native_id,
                alternate_albums=item.acquisition.alternate_albums,
            )
            if refreshed != acquisition:
                acquisition = self.queue.upsert_acquisition(refreshed)
        missing = [
            occurrence
            for occurrence in item.occurrences
            if self.queue.occurrence(occurrence.key) is None
        ]
        if missing:
            self.queue.add_occurrences(missing)
        persisted = self._refresh_acquisition(acquisition.id)
        # Alternate albums are part of the occurrence's track metadata, not
        # a column of the acquisition row: re-reading the row would drop
        # them, and the run would only search the primary album.
        if item.acquisition.alternate_albums:
            persisted = replace(
                persisted,
                alternate_albums=item.acquisition.alternate_albums,
            )
        return persisted

    def _refresh_acquisition(self, identifier: str) -> Acquisition:
        return self.queue.acquisition(identifier) or self.queue.upsert_acquisition(
            Acquisition(id=identifier, key=identifier, title="", artist="", kind="track")
        )

    # -- acquisition loop ------------------------------------------------
    def _acquire(self, item: AcquisitionPlan, acquisition: Acquisition) -> _PlanOutcome:
        remaining = list(item.occurrences)
        if not remaining:
            return _PlanOutcome(state=State.COMPLETE)

        self._state(acquisition.id, State.SEARCHING)
        self._emit("searching", acquisition=acquisition)

        last_reason: str | None = None
        hard_reason = False
        completed: list[str] = []

        # 1. Resume: a persisted hash that is still present in qBittorrent is
        #    waited on and imported; it is never re-added.
        resumed = self._resume_record(acquisition)
        if resumed is not None:
            resumed_release = self._selected_release(acquisition, resumed)
            with self._release_lock(resumed.info_hash):
                resumed_outcome = self._process_resumed(
                    item, acquisition, resumed, resumed_release, remaining
                )
            completed.extend(
                occurrence.key for occurrence in resumed_outcome.imported
            )
            remaining = list(resumed_outcome.remaining)
            if not remaining:
                self._state(acquisition.id, State.COMPLETE)
                return _PlanOutcome(
                    completed=tuple(completed), state=State.COMPLETE
                )
            last_reason = resumed_outcome.reason
            hard_reason = resumed_outcome.hard

        # 2. Search and select.
        search = self._search(acquisition)
        if not search.selection.selected:
            reason = search.reason or search.selection.reason or REASON_NO_RELEASE
            hard = reason.startswith(REASON_INDEXER)
            outcome = self._finish_remaining(
                item, acquisition, remaining, reason, hard=hard
            )
            return self._merge_outcome(completed, outcome)

        # 3. Try candidates best-first.  A failed release is retried once,
        #    then the next candidate is tried for the still-wanted tracks.
        for ranked in search.selection.selected:
            if not remaining:
                break
            release = ranked.release
            if self._is_exhausted(acquisition, release):
                candidate = self._candidate(acquisition, release)
                last_reason = (
                    f"{REASON_DOWNLOAD}: {candidate.reason}"
                    if candidate and candidate.reason
                    else f"{REASON_DOWNLOAD}: release previously failed"
                )
                hard_reason = True
                continue

            self._emit(
                "selected", acquisition=acquisition, release=release
            )
            # Two acquisitions can resolve to the same torrent (a discography
            # pack, for example).  Serialize them so one cannot delete the
            # payload while the other is importing it.
            lock_key = release.info_hash or release_identity(release)
            with self._release_lock(lock_key):
                space_reason, reserved = self._reserve_space(release)
                if space_reason is not None:
                    self._record_candidate(
                        acquisition, release, reason=space_reason
                    )
                    last_reason = space_reason
                    hard_reason = True
                    continue

                try:
                    download = self._download(item, acquisition, release)
                    if not download.ok:
                        last_reason = (
                            download.reason
                            or f"{REASON_DOWNLOAD}: unknown error"
                        )
                        hard_reason = True
                        continue

                    result = self._import(
                        item, acquisition, download.complete, release, remaining
                    )
                    completed.extend(
                        occurrence.key for occurrence in result.imported
                    )
                    imported_keys = {
                        occurrence.key for occurrence in result.imported
                    }
                    if imported_keys:
                        remaining = [
                            occurrence
                            for occurrence in remaining
                            if occurrence.key not in imported_keys
                        ]
                    if not remaining:
                        self._state(acquisition.id, State.COMPLETE)
                        self._cleanup(download.info_hash)
                        return _PlanOutcome(
                            completed=tuple(completed), state=State.COMPLETE
                        )

                    self._cleanup(download.info_hash)
                    last_reason = (
                        result.reason
                        or f"{REASON_IMPORT}: track missing from release"
                    )
                    self._record_candidate(
                        acquisition,
                        release,
                        reason=last_reason,
                        selected=False,
                    )
                    hard_reason = result.hard
                finally:
                    self._release_space(reserved)

        # 4. No candidate satisfied the remaining occurrences.
        if not last_reason:
            last_reason = search.selection.reason or REASON_NO_RELEASE
        outcome = self._finish_remaining(
            item, acquisition, remaining, last_reason, hard=hard_reason
        )
        return self._merge_outcome(completed, outcome)

    @staticmethod
    def _merge_outcome(completed: Sequence[str], outcome: _PlanOutcome) -> _PlanOutcome:
        return replace(
            outcome,
            completed=tuple(completed) + tuple(outcome.completed),
            state=State.COMPLETE if not outcome.unmatched and not outcome.failed else outcome.state,
        )

    # -- resume ----------------------------------------------------------
    def _resume_record(self, acquisition: Acquisition) -> TorrentRecord | None:
        for record in reversed(self.queue.torrents(acquisition.id)):
            if self._status(record.info_hash) is not None:
                return record
        return None

    def _process_resumed(
        self,
        item: AcquisitionPlan,
        acquisition: Acquisition,
        record: TorrentRecord,
        release: Release | None,
        remaining: Sequence[WantedOccurrence],
    ) -> _ImportOutcome:
        self._state(acquisition.id, State.DOWNLOADING)
        self._emit(
            "selected",
            acquisition=acquisition,
            release=release,
            message="reattached to existing torrent",
        )
        if release is not None:
            # CLI renders ``message`` only when release is None; keep the
            # human-readable reattach notice without dropping the release
            # from progress consumers that use it.
            self._emit(
                "selected",
                acquisition=acquisition,
                release=None,
                message="reattached to existing torrent",
            )
        self._emit_downloading(acquisition, record.info_hash, release)

        failure: str | None = None
        attempts = 0
        while attempts < self.max_attempts:
            attempts += 1
            try:
                outcome = self.client.wait(record.info_hash)
            except Exception as error:  # noqa: BLE001 - reported as a failure
                outcome = TorrentFailure(
                    info_hash=record.info_hash,
                    reason="error",  # type: ignore[arg-type]
                    message=f"{type(error).__name__}: {error}",
                )
            if self._is_complete(outcome):
                complete = self._complete_from(outcome, record)
                result = self._import(
                    item, acquisition, complete, release, list(remaining)
                )
                self._cleanup(record.info_hash)
                return result
            failure = self._failure_reason(outcome)
            self._record_download_failure(acquisition, release, failure)
            self._update_torrent(record.info_hash, state="error", error=failure)
            self._sleep(0)

        # The persisted torrent never completed. Remove it before searching:
        # otherwise the next cycle reattaches to the same dead hash and burns
        # the whole wait again instead of trying the next release.
        try:
            self.client.remove(record.info_hash, delete_files=True)
        except Exception:  # noqa: BLE001 - discarding a dead torrent is best effort
            log.warning("could not remove failed torrent %s", record.info_hash)
        self._update_torrent(record.info_hash, state="removed", progress=0.0)

        return _ImportOutcome(
            remaining=tuple(remaining),
            reason=failure or f"{REASON_DOWNLOAD}: persisted torrent failed",
            hard=True,
        )

    # -- search and selection -------------------------------------------
    def _search(self, acquisition: Acquisition) -> _SearchResult:
        releases: list[Release] = []
        seen: set[str] = set()
        error: str | None = None

        for query in search_queries(acquisition):
            with self._cache_lock:
                cached = self._cache.get(query)
            if cached is None:
                try:
                    cached = tuple(self.indexer.search(query))
                except IndexerError as failure:
                    error = f"{REASON_INDEXER}: {failure}"
                    log.warning("search %r failed: %s", query, failure)
                    continue
                except Exception as failure:  # noqa: BLE001 - indexer boundary
                    error = f"{REASON_INDEXER}: {type(failure).__name__}: {failure}"
                    log.warning("search %r failed: %s", query, failure)
                    continue
                with self._cache_lock:
                    self._cache.put(query, cached)
            for release in cached:
                identity = release_identity(release)
                if identity in seen:
                    continue
                seen.add(identity)
                releases.append(release)

        selection = self._choose(releases, acquisition)
        self._record_selection(acquisition, selection)
        if not selection.selected and error is not None:
            return _SearchResult(selection=selection, reason=error)
        return _SearchResult(selection=selection)

    def _choose(self, releases: list[Release], acquisition: Acquisition) -> Selection:
        selector = self.selector
        function = selector if callable(selector) else getattr(selector, "choose", None)
        if function is None:
            raise TypeError("selector must be callable or expose choose()")

        kwargs = {
            "allow_lossy": self.allow_lossy,
            "allow_better": self.allow_better,
            "min_seeders": self.min_seeders,
        }
        supported = self._supported_kwargs(function, kwargs)
        raw = function(releases, acquisition, self.quality, **supported)
        return self._as_selection(raw)

    @staticmethod
    def _supported_kwargs(function: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            parameters = inspect.signature(function).parameters
        except (TypeError, ValueError):
            return kwargs
        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            return kwargs
        return {name: value for name, value in kwargs.items() if name in parameters}

    @staticmethod
    def _as_selection(raw: Any) -> Selection:
        if isinstance(raw, Selection):
            return raw
        if raw is None:
            return Selection(reason=REASON_NO_RELEASE)
        if isinstance(raw, Release):
            from jukebox.torrent._match import RankedRelease

            return Selection(selected=(RankedRelease(raw, 0.0),))
        if isinstance(raw, (list, tuple)):
            from jukebox.torrent._match import RankedRelease

            selected = tuple(
                item if hasattr(item, "release") else RankedRelease(item, 0.0)
                for item in raw
            )
            return Selection(selected=selected)
        selected = tuple(getattr(raw, "selected", ()) or ())
        rejected = tuple(getattr(raw, "rejected", ()) or ())
        reason = getattr(raw, "reason", None)
        return Selection(selected=selected, rejected=rejected, reason=reason)

    def _record_selection(self, acquisition: Acquisition, selection: Selection) -> None:
        existing = {candidate.identity: candidate for candidate in self.queue.candidates(acquisition.id)}
        for entry in selection.rejected:
            self.queue.add_candidate(
                Candidate(
                    acquisition_id=acquisition.id,
                    release=entry.release,
                    score=entry.score,
                    selected=False,
                    reason=entry.reason,
                )
            )
        for entry in selection.selected:
            identity = release_identity(entry.release)
            previous = existing.get(identity)
            if previous is not None and previous.reason and not previous.selected:
                # Keep the persisted failure reason; a later run must not
                # pretend a dead release is fresh.
                continue
            self.queue.add_candidate(
                Candidate(
                    acquisition_id=acquisition.id,
                    release=entry.release,
                    score=entry.score,
                    selected=False,
                )
            )

    # -- download --------------------------------------------------------
    def _download(
        self,
        item: AcquisitionPlan,
        acquisition: Acquisition,
        release: Release,
    ) -> _DownloadResult:
        try:
            source = self._source(release)
        except (TypeError, ValueError) as error:
            reason = f"{REASON_DOWNLOAD}: unusable release source: {error}"
            self._record_candidate(acquisition, release, reason=reason)
            return _DownloadResult(reason=reason)
        if source is None:
            reason = f"{REASON_DOWNLOAD}: release has no magnet or torrent URL"
            self._record_candidate(acquisition, release, reason=reason)
            return _DownloadResult(reason=reason)

        attempts = self._candidate_attempts(acquisition, release)
        last_reason: str | None = None
        info_hash = release.info_hash
        save_path: Path | None = None
        handle = None
        restarted_from_cache = False

        while attempts < self.max_attempts:
            attempts += 1
            if handle is None:
                add_source = source
                if restarted_from_cache and info_hash:
                    # A magnet or tracker download URL can leave qBittorrent
                    # stuck at metaDL with zero peers while the same info
                    # hash is healthy when its .torrent (with trackers) is
                    # fetched from a public cache.  Drop the dead session and
                    # retry from that copy.
                    try:
                        self.client.remove(info_hash, delete_files=True)
                    except Exception:  # noqa: BLE001 - discarding is best effort
                        log.warning("could not remove stalled torrent %s", info_hash)
                    add_source = TorrentSource.torrent_url(
                        f"https://itorrents.net/torrent/{info_hash}.torrent",
                        name=release.title,
                        info_hash=info_hash,
                        download=True,
                    )
                save_path = self._save_path(acquisition, info_hash or release)
                try:
                    handle = self.client.add(add_source, save_path=str(save_path))
                except Exception as error:  # noqa: BLE001 - client boundary
                    last_reason = (
                        f"{REASON_DOWNLOAD}: {type(error).__name__}: {error}"
                    )
                    self._record_candidate(
                        acquisition, release, reason=last_reason
                    )
                    continue

                info_hash = getattr(handle, "info_hash", None) or info_hash
                if info_hash:
                    info_hash = normalize_info_hash(info_hash) or info_hash
                # Persist hash and state *before* waiting so a crash can
                # reattach instead of adding the same torrent twice.  Also
                # persist the selected release now: a crash after add() must
                # still know which release failed when the resumed torrent is
                # rejected, otherwise the dead release can be re-added.
                self.queue.select_release(acquisition.id, release)
                self._persist_torrent(
                    acquisition,
                    info_hash or acquisition.id,
                    save_path,
                    state="downloading",
                    progress=0.0,
                    name=getattr(handle, "name", None) or release.title,
                )
                self._state(acquisition.id, State.DOWNLOADING)
                self._emit_downloading(
                    acquisition, info_hash or acquisition.id, release
                )
                if info_hash:
                    self._prioritize_files(info_hash, item.occurrences)

            if not info_hash:
                last_reason = f"{REASON_DOWNLOAD}: torrent hash could not be determined"
                self._record_candidate(acquisition, release, reason=last_reason)
                break

            try:
                outcome = self.client.wait(info_hash)
            except Exception as error:  # noqa: BLE001 - client boundary
                outcome = TorrentFailure(
                    info_hash=info_hash,
                    reason="error",  # type: ignore[arg-type]
                    message=f"{type(error).__name__}: {error}",
                )

            if self._is_complete(outcome):
                self._record_candidate(
                    acquisition, release, selected=True
                )
                self._update_torrent(info_hash, state="complete", progress=1.0)
                return _DownloadResult(
                    complete=self._complete_from(
                        outcome,
                        TorrentRecord(
                            info_hash=info_hash,
                            acquisition_id=acquisition.id,
                            save_path=str(save_path or self._download_root),
                        ),
                    ),
                    info_hash=info_hash,
                    save_path=save_path,
                    attempts=attempts,
                )

            last_reason = self._failure_reason(outcome)
            self._record_candidate(acquisition, release, reason=last_reason)
            self._update_torrent(info_hash, state="error", error=last_reason)
            stalled = (
                isinstance(outcome, TorrentFailure)
                and getattr(outcome, "reason", None)
                in (TorrentFailureReason.STALLED, "stalled")
            )
            if (
                stalled
                and info_hash
                and not restarted_from_cache
                and attempts < self.max_attempts
            ):
                # Retry the same hash once through the torrent cache rather
                # than waiting on the same dead magnet a second time.  A hard
                # completion timeout is not a dead swarm: leave that torrent
                # in place so the next run can reattach to it.
                restarted_from_cache = True
                handle = None
                continue
            # Only STALLED has a cache-restart retry.  TIMEOUT, ERROR and
            # MISSING_FILES must leave the handle instead of calling wait()
            # on it again, which would double the completion timeout.
            break

        return _DownloadResult(
            reason=last_reason or f"{REASON_DOWNLOAD}: release previously failed",
            attempts=attempts,
        )

    def _source(self, release: Release) -> TorrentSource | None:
        # A malformed persisted/indexer hash must not make TorrentSource raise;
        # normalize it and let a valid magnet derive the real hash instead.
        info_hash = (
            normalize_info_hash(release.info_hash) if release.info_hash else None
        )
        if release.magnet_url:
            magnet_hash = info_hash or info_hash_from_magnet(release.magnet_url)
            return TorrentSource.magnet(
                release.magnet_url,
                name=release.title,
                info_hash=normalize_info_hash(magnet_hash) if magnet_hash else None,
            )
        torrent_url = self._authenticated(release.torrent_url)
        if torrent_url:
            return TorrentSource.torrent_url(
                torrent_url, name=release.title, info_hash=info_hash
            )
        if info_hash:
            return TorrentSource.magnet(
                f"magnet:?xt=urn:btih:{info_hash}",
                name=release.title,
                info_hash=info_hash,
            )
        return None

    def _prioritize_files(
        self, info_hash: str, occurrences: Sequence[WantedOccurrence]
    ) -> None:
        """Download only the files the wanted tracks need, when names are clear.

        An album pack is often ten times the size of the one track that was
        asked for.  qBittorrent can skip files that are not needed; if the
        filenames cannot be matched confidently, everything is downloaded so
        tags still decide the match at import time.
        """

        setter = getattr(self.client, "set_file_priorities", None)
        lister = getattr(self.client, "files", None)
        if setter is None or lister is None:
            return

        files: list[Any] = []
        deadline = time.monotonic() + 60.0
        while not files and time.monotonic() < deadline:
            try:
                files = list(lister(info_hash))
            except Exception:  # noqa: BLE001 - optional optimisation
                return
            if files:
                break
            self._sleep(1.0)
        if not files:
            return

        from jukebox.torrent._import import pack_files_for_tracks

        # pack_files_for_tracks() already returns a set of file indexes, so
        # repeated occurrences are harmless.  Deduplicating by (title,
        # artist) collapsed distinct tracks (two "Intro" tracks, live/studio
        # variants) and left the second file marked priority 0.
        tracks = [occurrence.track for occurrence in occurrences]
        chosen = pack_files_for_tracks([str(item.name) for item in files], tracks)
        if not chosen:
            return
        priorities = {index: 0 for index in range(len(files))}
        for index in chosen:
            priorities[index] = 1
        try:
            setter(info_hash, priorities)
        except Exception:  # noqa: BLE001 - optional optimisation
            log.debug("could not set file priorities for %s", info_hash)

    def _authenticated(self, url: str | None) -> str | None:
        """Restore the indexer API key a release URL was redacted with.

        Releases are persisted without the configured key, but Prowlarr's
        download URL needs it.  Indexers expose ``authenticated_url`` for
        exactly this hop; fakes and magnet-only indexers may not have it.
        """

        restore = getattr(self.indexer, "authenticated_url", None)
        return restore(url) if callable(restore) else url

    def _save_path(
        self, acquisition: Acquisition, identity: object
    ) -> Path:
        token = str(identity)
        if isinstance(identity, Release):
            token = (
                identity.info_hash
                or (identity.magnet_url and info_hash_from_magnet(identity.magnet_url))
                or acquisition.id
            )
        token = getattr(identity, "info_hash", None) or token
        safe = "".join(
            character if character.isalnum() or character in "._-" else "_"
            for character in str(token)
        )
        return self._download_root / (safe or acquisition.id)

    def _persist_torrent(
        self,
        acquisition: Acquisition,
        info_hash: str,
        save_path: Path | None,
        *,
        state: str,
        progress: float | None,
        name: str | None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        self.queue.record_torrent(
            TorrentRecord(
                info_hash=info_hash,
                acquisition_id=acquisition.id,
                save_path=str(save_path or self._download_root),
                state=state,
                progress=progress,
                name=name,
                added_at=now,
                updated_at=now,
            )
        )

    def _update_torrent(
        self,
        info_hash: str,
        *,
        state: str,
        progress: float | None = None,
        error: str | None = None,
    ) -> None:
        record = self.queue.torrent(info_hash)
        if record is None:
            return
        self.queue.record_torrent(
            replace(
                record,
                state=state,
                progress=record.progress if progress is None else progress,
                error=error,
                updated_at=datetime.now(UTC).isoformat(),
            )
        )

    def _status(self, info_hash: str) -> Any | None:
        try:
            return self.client.status(info_hash)
        except Exception:  # noqa: BLE001 - status is advisory for resume
            return None

    @staticmethod
    def _is_complete(outcome: Any) -> bool:
        if outcome is None or isinstance(outcome, TorrentFailure):
            return False
        if isinstance(outcome, TorrentComplete):
            return True
        if getattr(outcome, "is_complete", False):
            return True
        return bool(
            getattr(outcome, "content_path", None)
            and not getattr(outcome, "reason", None)
        )

    @staticmethod
    def _complete_from(outcome: Any, record: TorrentRecord) -> TorrentComplete:
        if isinstance(outcome, TorrentComplete):
            return outcome
        content = getattr(outcome, "content_path", None) or record.save_path
        save = getattr(outcome, "save_path", None) or record.save_path
        name = getattr(outcome, "name", None) or record.name or "release"
        files = tuple(getattr(outcome, "files", ()) or ())
        return TorrentComplete(
            info_hash=getattr(outcome, "info_hash", None) or record.info_hash,
            content_path=Path(content),
            save_path=Path(save),
            name=name,
            files=files,
            status=getattr(outcome, "status", None),
        )

    @staticmethod
    def _failure_reason(outcome: Any) -> str:
        if isinstance(outcome, TorrentFailure):
            detail = outcome.message or outcome.reason
            return f"{REASON_DOWNLOAD}: {detail}"
        reason = getattr(outcome, "reason", None)
        message = getattr(outcome, "message", None)
        detail = message or reason or type(outcome).__name__
        return f"{REASON_DOWNLOAD}: {detail}"

    def _record_download_failure(
        self, acquisition: Acquisition, release: Release | None, reason: str
    ) -> None:
        if release is None:
            return
        self._record_candidate(acquisition, release, reason=reason)

    # -- import ----------------------------------------------------------
    def _import(
        self,
        item: AcquisitionPlan,
        acquisition: Acquisition,
        complete: TorrentComplete,
        release: Release | None,
        occurrences: list[WantedOccurrence],
    ) -> _ImportOutcome:
        # The importer writes a shared destination through a fixed ``.part``
        # file.  Two imports of the same track would race on that path, so
        # imports are serialized; downloads still overlap and queue up behind
        # this lock only once their torrent has finished.
        with self._import_lock:
            return self._import_locked(
                item, acquisition, complete, release, occurrences
            )

    def _import_locked(
        self,
        item: AcquisitionPlan,
        acquisition: Acquisition,
        complete: TorrentComplete,
        release: Release | None,
        occurrences: list[WantedOccurrence],
    ) -> _ImportOutcome:
        self._state(acquisition.id, State.IMPORTING)
        self._emit(
            "importing",
            acquisition=acquisition,
            release=release,
            path=str(complete.content_path),
        )
        try:
            raw = self._call_importer(complete, occurrences)
        except Exception as error:  # noqa: BLE001 - importer boundary
            return _ImportOutcome(
                remaining=tuple(occurrences),
                reason=f"{REASON_IMPORT}: {type(error).__name__}: {error}",
                hard=True,
            )
        result = self._as_import_result(raw, complete, occurrences)

        by_key = {occurrence.key: occurrence for occurrence in occurrences}
        imported: list[WantedOccurrence] = []
        for entry in result.imported:
            occurrence = by_key.get(entry.key)
            if occurrence is None:
                continue
            self.queue.complete_occurrence(
                occurrence.key, entry.path, satisfied_by=occurrence.key
            )
            imported.append(occurrence)
            self._emit(
                "done",
                acquisition=acquisition,
                occurrence=occurrence,
                release=release,
                path=entry.path,
                quality=entry.quality,
                indexer=release.indexer if release is not None else None,
            )

        imported_keys = {occurrence.key for occurrence in imported}
        remaining = tuple(
            occurrence
            for occurrence in occurrences
            if occurrence.key not in imported_keys
        )
        reason = result.reason
        if not reason and remaining:
            reason = f"{REASON_IMPORT}: track missing from downloaded release"
        hard = bool(result.failed) and not imported
        if result.failed and imported:
            # Some tracks were written; the rest may still come from the next
            # candidate, so this is a partial success, not a hard failure.
            hard = False
        if reason and result.failed:
            hard = not imported

        return _ImportOutcome(
            imported=tuple(imported),
            remaining=remaining,
            reason=reason,
            hard=hard,
        )

    def _call_importer(
        self, complete: TorrentComplete, occurrences: list[WantedOccurrence]
    ) -> Any:
        importer = self.importer
        function = getattr(importer, "import_torrent", None)
        if function is None:
            function = getattr(importer, "import_completed", None)
        if function is None and callable(importer):
            function = importer
        if function is None:
            raise TypeError("importer must expose import_torrent()")

        try:
            signature: inspect.Signature | None = inspect.signature(function)
        except (TypeError, ValueError):
            signature = None
        parameters = {} if signature is None else signature.parameters

        names = set(parameters)
        if names and "complete" not in names and "torrent" not in names and (
            "content_path" in names
            or "files" in names
            or "file_list" in names
            or "torrent_files" in names
        ):
            # A ticket-12-style importer takes the completed path and file
            # list rather than the qBittorrent value object.  Build its call
            # from parameter names so both shapes work without duplicating
            # any import logic here.
            return function(**self._importer_kwargs(names, complete, occurrences))

        kwargs = {"quality": self.quality, "allow_better": self.allow_better}
        supported = self._supported_kwargs(function, kwargs)

        if signature is None:
            return function(complete, occurrences, **supported)

        try:
            signature.bind(complete, occurrences, **supported)
        except TypeError:
            # Not the (complete, occurrences) shape: some importers take the
            # content path and file list positionally.  Decide from the
            # signature before calling; never catch TypeError from the
            # importer body, or it would run twice and mask its real error.
            try:
                signature.bind(
                    complete.content_path,
                    complete.files,
                    occurrences,
                    **supported,
                )
            except TypeError:
                return function(complete, occurrences, **supported)
            return function(
                complete.content_path,
                complete.files,
                occurrences,
                **supported,
            )
        return function(complete, occurrences, **supported)

    def _importer_kwargs(
        self,
        names: set[str],
        complete: TorrentComplete,
        occurrences: list[WantedOccurrence],
    ) -> dict[str, Any]:
        values: dict[str, Any] = {
            "complete": complete,
            "torrent": complete,
            "content_path": complete.content_path,
            "path": complete.content_path,
            "files": complete.files,
            "file_list": complete.files,
            "torrent_files": complete.files,
            "occurrences": occurrences,
            "wanted": occurrences,
            "wanted_occurrences": occurrences,
            "tracks": occurrences,
            "quality": self.quality,
            "ceiling": self.quality,
            "allow_better": self.allow_better,
            "options": {},
        }
        return {name: value for name, value in values.items() if name in names}

    @staticmethod
    def _as_import_result(
        raw: Any,
        complete: TorrentComplete,
        occurrences: list[WantedOccurrence],
    ) -> ImportResult:
        if isinstance(raw, ImportResult):
            return raw
        if raw is None:
            # A minimal importer that performs the work in place may return
            # nothing.  Treat that as "all wanted occurrences were imported"
            # rather than silently dropping them from the queue.
            return ImportResult(
                imported=tuple(
                    ImportedTrack(occurrence.key, complete.content_path)
                    for occurrence in occurrences
                )
            )
        if isinstance(raw, Mapping):
            imported = []
            for key, value in raw.items():
                path = value
                quality = None
                if isinstance(value, tuple):
                    path = value[0]
                    quality = value[1] if len(value) > 1 else None
                imported.append(ImportedTrack(str(key), path, quality))
            imported_keys = {item.key for item in imported}
            missing = tuple(
                occurrence.key
                for occurrence in occurrences
                if occurrence.key not in imported_keys
            )
            return ImportResult(imported=tuple(imported), missing=missing)

        if isinstance(raw, (list, tuple)):
            imported = []
            for index, value in enumerate(raw):
                if isinstance(value, ImportedTrack):
                    imported.append(value)
                elif isinstance(value, tuple) and len(value) >= 2:
                    imported.append(ImportedTrack(str(value[0]), value[1], value[2] if len(value) > 2 else None))
                elif isinstance(value, (str, Path)) and index < len(occurrences):
                    imported.append(ImportedTrack(occurrences[index].key, value))
            imported_keys = {item.key for item in imported}
            missing = tuple(
                occurrence.key
                for occurrence in occurrences
                if occurrence.key not in imported_keys
            )
            return ImportResult(imported=tuple(imported), missing=missing)

        imported_raw = getattr(raw, "imported", ()) or ()
        imported: list[ImportedTrack] = []
        for entry in imported_raw:
            if isinstance(entry, ImportedTrack):
                imported.append(entry)
            elif isinstance(entry, tuple) and len(entry) >= 2:
                imported.append(
                    ImportedTrack(
                        str(entry[0]), entry[1], entry[2] if len(entry) > 2 else None
                    )
                )
            else:
                key = getattr(entry, "key", None) or getattr(entry, "occurrence_key", None)
                path = getattr(entry, "path", None) or getattr(entry, "imported_path", None)
                quality = getattr(entry, "quality", None)
                if key is not None and path is not None:
                    imported.append(ImportedTrack(str(key), path, quality))

        missing_raw = getattr(raw, "missing", ()) or ()
        missing = tuple(
            value
            if isinstance(value, str)
            else (
                getattr(value, "key", None)
                or getattr(value, "occurrence_key", None)
                or str(value)
            )
            for value in missing_raw
        )
        failed_raw = getattr(raw, "failed", ()) or ()
        failed: list[tuple[str, str]] = []
        for value in failed_raw:
            if isinstance(value, tuple) and len(value) >= 2:
                failed.append((str(value[0]), str(value[1])))
            else:
                key = getattr(value, "key", None) or getattr(value, "occurrence_key", None)
                reason = getattr(value, "reason", str(value))
                if key is not None:
                    failed.append((str(key), str(reason)))
        reason = getattr(raw, "reason", None)
        if not imported:
            imported_keys = set()
        else:
            imported_keys = {item.key for item in imported}
        if not missing:
            missing = tuple(
                occurrence.key
                for occurrence in occurrences
                if occurrence.key not in imported_keys
                and occurrence.key not in {key for key, _ in failed}
            )
        return ImportResult(
            imported=tuple(imported),
            missing=missing,
            failed=tuple(failed),
            reason=reason,
        )

    # -- finish ----------------------------------------------------------
    def _finish_remaining(
        self,
        item: AcquisitionPlan,
        acquisition: Acquisition,
        remaining: Sequence[WantedOccurrence],
        reason: str,
        *,
        hard: bool,
    ) -> _PlanOutcome:
        state = State.FAILED if hard else State.UNMATCHED
        keys: list[str] = []
        for occurrence in remaining:
            if self.queue.occurrence(occurrence.key) is None:
                continue
            self.queue.set_occurrence_status(
                occurrence.key, state, reason=reason
            )
            self._emit(
                "failed" if hard else "unmatched",
                acquisition=acquisition,
                occurrence=occurrence,
                reason=reason,
            )
            keys.append(occurrence.key)

        if keys:
            self.queue.set_acquisition_state(acquisition.id, state, reason=reason)
        return _PlanOutcome(
            unmatched=() if hard else tuple(keys),
            failed=tuple(keys) if hard else (),
            hard=hard,
            state=state,
            reason=reason,
        )

    # -- candidate persistence / helpers --------------------------------
    def _candidate(
        self, acquisition: Acquisition, release: Release
    ) -> Candidate | None:
        identity = release_identity(release)
        for candidate in self.queue.candidates(acquisition.id):
            if candidate.identity == identity:
                return candidate
        return None

    def _candidate_attempts(
        self, acquisition: Acquisition, release: Release
    ) -> int:
        candidate = self._candidate(acquisition, release)
        return 0 if candidate is None else candidate.attempts

    def _is_exhausted(self, acquisition: Acquisition, release: Release) -> bool:
        candidate = self._candidate(acquisition, release)
        return bool(
            candidate is not None
            and candidate.attempts >= self.max_attempts
            and candidate.reason
            and not candidate.selected
        )

    def _record_candidate(
        self,
        acquisition: Acquisition,
        release: Release,
        *,
        reason: str | None = None,
        selected: bool = False,
    ) -> None:
        previous = self._candidate(acquisition, release)
        self.queue.add_candidate(
            Candidate(
                acquisition_id=acquisition.id,
                release=release,
                score=0.0 if previous is None else previous.score,
                selected=selected,
                reason=reason,
                attempts=1 if reason is not None else 0,
            )
        )

    def _release_lock(self, key: str) -> threading.Lock:
        """One lock per torrent identity, shared by this run's workers."""

        with self._release_locks_guard:
            lock = self._release_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._release_locks[key] = lock
            return lock

    def _reserve_space(self, release: Release) -> tuple[str | None, int]:
        """Check free space and claim the release's bytes for this run.

        Returning the reserved amount lets the caller release it in a
        ``finally``.  Without the reservation two parallel preflights would
        both see the same free bytes and both accept a release that cannot fit
        beside the other.
        """

        size = release.size
        if not size or size <= 0:
            return None, 0
        with self._space_lock:
            free = self._free_bytes(self._download_root)
            if free is None:
                return None, 0
            available = free - self._reserved_bytes
            if size > available:
                return (
                    f"{REASON_NO_SPACE}: release needs {size} bytes,"
                    f" {available} bytes available"
                    f" ({self._reserved_bytes} reserved by other downloads)"
                ), 0
            self._reserved_bytes += size
            return None, size

    def _release_space(self, size: int) -> None:
        if size <= 0:
            return
        with self._space_lock:
            self._reserved_bytes = max(0, self._reserved_bytes - size)

    def _free_bytes(self, path: Path) -> int | None:
        source = self._free_space
        if callable(source):
            try:
                value = source(path)
            except Exception:  # noqa: BLE001 - preflight must not crash
                return None
            return None if value is None else int(value)
        if isinstance(source, int):
            return source
        probe = path
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            return shutil.disk_usage(probe).free
        except OSError:
            return None

    def _selected_release(
        self, acquisition: Acquisition, record: TorrentRecord | None = None
    ) -> Release | None:
        candidates = self.queue.candidates(acquisition.id)
        if record is not None:
            record_hash = normalize_info_hash(record.info_hash) or record.info_hash
            for candidate in candidates:
                candidate_hash = self._release_hash(candidate.release)
                if candidate_hash is not None and candidate_hash == record_hash:
                    return candidate.release
        selected = acquisition.selected
        if selected is not None:
            return selected
        for candidate in candidates:
            if candidate.selected:
                return candidate.release
        return None

    @staticmethod
    def _release_hash(release: Release) -> str | None:
        raw = release.info_hash
        if not raw and release.magnet_url:
            raw = info_hash_from_magnet(release.magnet_url)
        if not raw:
            return None
        return normalize_info_hash(raw) or raw

    def _cleanup(self, info_hash: str | None) -> None:
        if not info_hash:
            return
        if self.keep_torrents:
            self._update_torrent(info_hash, state="seeding", progress=1.0)
            return
        try:
            self.client.remove(info_hash, delete_files=True)
        except Exception:  # noqa: BLE001 - cleanup is best effort
            log.warning("could not remove torrent %s after import", info_hash)
        self._update_torrent(info_hash, state="removed", progress=1.0)

    def _state(self, identifier: str, state: State, *, reason: str | None = None) -> None:
        try:
            self.queue.set_acquisition_state(identifier, state, reason=reason)
        except KeyError:  # pragma: no cover - _ensure_rows guarantees the row
            pass

    def _emit(self, kind: str, **values: Any) -> None:
        if self.progress is None:
            return
        event = ProgressEvent(kind=kind, **values)
        # Parallel acquisitions emit from several workers; one callback at a
        # time keeps CLI lines and TUI state transitions coherent.
        with self._emit_lock:
            try:
                self.progress(event)
            except TypeError:
                # A callback written against an older TUI may expect an event
                # name plus keyword data instead of one value object.
                self.progress(kind, **values)

    def _emit_downloading(
        self,
        acquisition: Acquisition,
        info_hash: str,
        release: Release | None,
    ) -> None:
        status = self._status(info_hash)
        progress = getattr(status, "progress", None)
        speed = getattr(status, "download_speed", None)
        state = getattr(status, "state", None)
        self._emit(
            "downloading",
            acquisition=acquisition,
            release=release,
            progress=None if progress is None else float(progress),
            speed=None if speed is None else int(speed),
            state=None if state is None else str(getattr(state, "value", state)),
        )


__all__ = [
    "AcquisitionRunner",
    "ImportResult",
    "ImportedTrack",
    "Importer",
    "MAX_CONSECUTIVE_FAILURES",
    "MAX_PARALLEL",
    "ProgressEvent",
    "RunReport",
]
