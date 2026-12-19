"""Queue: the legacy track store plus the torrent acquisition store (v2).

Two APIs live side by side during the migration:

* the original ``add``/``pending``/``complete``/``fail``/``requeue_failed``
  track API, kept byte-for-byte compatible so the still-shipping streaming
  CLI and TUI keep working, and
* the acquisition API (``add_occurrences`` and friends) that the torrent
  backend uses.

``SqliteQueue`` stores the new model in ``acquisitions``/``wanted``/
``candidates``/``torrents`` and records ``schema_version`` in ``meta``.  A
v1 database is copied to a timestamped ``.bak`` before its rows are migrated;
the legacy ``tracks`` table is never altered or deleted.
"""

import functools
import json
import shutil
import sqlite3
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import Enum, auto
from pathlib import Path
from typing import Any

from jukebox.domain import Release, Track
from jukebox.queue._model import (
    Acquisition,
    Candidate,
    OccurrenceKind,
    OccurrenceReport,
    State,
    TorrentRecord,
    WantedOccurrence,
    release_from_dict,
    release_identity,
    release_to_dict,
)

SCHEMA_VERSION = 3


def _synchronized(method):
    """Serialize one queue method on the instance's re-entrant lock.

    Queue calls are short next to the network and disk waits the acquisition
    runner performs, so one coarse lock per queue is cheaper than teaching
    every caller how to coordinate.  ``RLock`` lets an implementation method
    call another public method without deadlocking.
    """

    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


def _synchronized_public_methods(cls):
    """Apply :func:`_synchronized` to every public method of ``cls``.

    The runner uses a queue from several worker threads; making the guarantee
    live here (rather than in a caller-side adapter) is what keeps the two
    implementations interchangeable.
    """

    for name, value in list(vars(cls).items()):
        if name.startswith("_") or not callable(value):
            continue
        setattr(cls, name, _synchronized(value))
    return cls


class Status(Enum):
    """Legacy track status; the acquisition store uses :class:`State`."""

    PENDING = auto()
    COMPLETE = auto()
    FAILED = auto()


@dataclass(frozen=True, slots=True)
class AddedReport:
    added: list[Track]
    skipped: list[Track]


class Queue(ABC):
    # -- legacy track API -------------------------------------------------
    @abstractmethod
    def add(self, tracks: list[Track]) -> AddedReport: ...

    @abstractmethod
    def pending(self, limit: int | None = None) -> list[Track]: ...

    @abstractmethod
    def complete(self, track: Track) -> None: ...

    @abstractmethod
    def fail(self, track: Track, reason: str) -> None: ...

    @abstractmethod
    def requeue_failed(self) -> int: ...

    # -- acquisition API (queue v2) --------------------------------------
    @abstractmethod
    def add_occurrences(
        self, occurrences: Iterable[WantedOccurrence]
    ) -> OccurrenceReport: ...

    @abstractmethod
    def occurrences(
        self, status: State | None = None, limit: int | None = None
    ) -> list[WantedOccurrence]: ...

    @abstractmethod
    def occurrence(self, key: str) -> WantedOccurrence | None: ...

    @abstractmethod
    def set_occurrence_status(
        self,
        key: str,
        status: State,
        *,
        reason: str | None = None,
        imported_path: str | None = None,
    ) -> None: ...

    @abstractmethod
    def set_occurrence_track(self, key: str, track: Track) -> None: ...

    @abstractmethod
    def complete_occurrence(
        self, key: str, imported_path: str, *, satisfied_by: str | None = None
    ) -> None: ...

    @abstractmethod
    def satisfy(
        self, keys: Iterable[str], imported_path: str, *, by: str | None = None
    ) -> None: ...

    @abstractmethod
    def upsert_acquisition(self, acquisition: Acquisition) -> Acquisition:
        """Insert or fully replace an acquisition row, including state.

        Every persistent field (state, attempts, selected release, reason and
        alternate albums) moves with the supplied value; metadata-only refresh
        while adding occurrences is a separate internal operation.
        """
        ...

    @abstractmethod
    def acquisition(self, identifier: str) -> Acquisition | None: ...

    @abstractmethod
    def acquisitions(self, state: State | None = None) -> list[Acquisition]: ...

    @abstractmethod
    def set_acquisition_state(
        self, identifier: str, state: State, *, reason: str | None = None
    ) -> None: ...

    @abstractmethod
    def select_release(self, identifier: str, release: Release | None) -> None: ...

    @abstractmethod
    def record_attempt(self, identifier: str) -> int: ...

    @abstractmethod
    def add_candidate(self, candidate: Candidate) -> None: ...

    @abstractmethod
    def candidates(self, acquisition_id: str) -> list[Candidate]: ...

    @abstractmethod
    def clear_candidates(self, acquisition_id: str) -> None: ...

    @abstractmethod
    def record_torrent(self, torrent: TorrentRecord) -> None: ...

    @abstractmethod
    def torrent(self, info_hash: str) -> TorrentRecord | None: ...

    @abstractmethod
    def torrents(self, acquisition_id: str | None = None) -> list[TorrentRecord]: ...

    @abstractmethod
    def remove_torrent(self, info_hash: str) -> None: ...


def retry_occurrences(
    queue: Queue, keys: Iterable[str] | None = None
) -> int:
    """Move failed/unmatched rows back to pending and clear exhausted candidates.

    Candidate attempt counts are persisted so transient torrent failures are
    not retried forever on an ordinary resume.  An explicit retry (the TUI
    action or the CLI ``--retry-failed`` flag) means the user wants those
    releases tried again, so the acquisition's stale candidates and selected
    release are cleared as well.
    """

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
            queue.clear_candidates(acquisition_id)
            queue.select_release(acquisition_id, None)
        except KeyError:
            pass
    return count


def _track_from_dict(payload: dict[str, Any]) -> Track:
    payload = dict(payload)
    payload["alternate_albums"] = tuple(payload.get("alternate_albums") or ())
    return Track(**payload)


def _track_to_dict(track: Track) -> dict[str, Any]:
    return asdict(track)


def _disambiguate_collisions(
    occurrences: Iterable[WantedOccurrence],
) -> list[WantedOccurrence]:
    """Keep distinct tracks that share a legacy occurrence key.

    Missing or duplicate numbering can still hand two different recordings
    the same album key when a caller constructs occurrences directly.  Group
    the batch first and append each track's native id only for those colliding
    keys, so unique keys keep their existing stable form and re-runs resolve
    to the same disambiguated keys.
    """

    items = [occurrence.grouped() for occurrence in occurrences]
    by_key: dict[str, list[tuple[int, WantedOccurrence]]] = {}
    for index, occurrence in enumerate(items):
        by_key.setdefault(occurrence.key, []).append((index, occurrence))
    for key, entries in by_key.items():
        if len(entries) < 2:
            continue
        identities = {
            (
                occurrence.track.native_id or occurrence.track.id,
                occurrence.track.title,
                occurrence.track.track_number,
                occurrence.track.disc_number,
            )
            for _, occurrence in entries
        }
        if len(identities) < 2:
            continue
        used: set[str] = set()
        for index, occurrence in entries:
            token = (
                occurrence.track.native_id
                or occurrence.track.id
                or str(index)
            )
            candidate = f"{key}:{token}"
            suffix = 2
            while candidate in used:
                candidate = f"{key}:{token}:{suffix}"
                suffix += 1
            used.add(candidate)
            items[index] = replace(occurrence, key=candidate)
    return items


@_synchronized_public_methods
class InMemoryQueue(Queue):
    def __init__(self) -> None:
        self._lock = threading.RLock()
        # legacy track API
        self._tracks: dict[str, Track] = {}
        self._status: dict[str, Status] = {}
        self._reasons: dict[str, str] = {}
        # acquisition API (dicts preserve insertion order, which is the
        # explicit ordering contract)
        self._occurrences: dict[str, WantedOccurrence] = {}
        self._acquisitions: dict[str, Acquisition] = {}
        self._candidates: dict[tuple[str, str], Candidate] = {}
        self._torrents: dict[str, TorrentRecord] = {}

    # -- legacy ----------------------------------------------------------
    def add(self, tracks: list[Track]) -> AddedReport:
        added: list[Track] = []
        skipped: list[Track] = []
        for track in tracks:
            status = self._status.get(track.id)
            if status is Status.PENDING or status is Status.COMPLETE:
                skipped.append(track)
                continue
            self._tracks[track.id] = track
            self._status[track.id] = Status.PENDING
            self._reasons.pop(track.id, None)
            added.append(track)
        return AddedReport(added=added, skipped=skipped)

    def pending(self, limit: int | None = None) -> list[Track]:
        tracks = [
            self._tracks[track_id]
            for track_id, status in self._status.items()
            if status is Status.PENDING
        ]
        return tracks if limit is None else tracks[:limit]

    def complete(self, track: Track) -> None:
        self._status[track.id] = Status.COMPLETE

    def fail(self, track: Track, reason: str) -> None:
        self._status[track.id] = Status.FAILED
        self._reasons[track.id] = reason

    def requeue_failed(self) -> int:
        failed = [
            track_id
            for track_id, status in self._status.items()
            if status is Status.FAILED
        ]
        for track_id in failed:
            self._status[track_id] = Status.PENDING
            self._reasons.pop(track_id, None)
        return len(failed)

    # -- acquisition API -------------------------------------------------
    def add_occurrences(
        self, occurrences: Iterable[WantedOccurrence]
    ) -> OccurrenceReport:
        added: list[WantedOccurrence] = []
        skipped: list[WantedOccurrence] = []
        for occurrence in _disambiguate_collisions(occurrences):
            self._ensure_acquisition(occurrence)
            existing = self._occurrences.get(occurrence.key)
            if existing is not None and existing.status in _ACTIVE_OR_DONE:
                skipped.append(existing)
                continue
            if existing is not None:
                occurrence = replace(
                    occurrence,
                    status=State.PENDING,
                    imported_path=None,
                    reason=None,
                    satisfied_by=None,
                )
                if existing.acquisition_id:
                    prior = self._acquisitions.get(existing.acquisition_id)
                    if prior is not None:
                        self._acquisitions[existing.acquisition_id] = replace(
                            prior,
                            state=State.PENDING,
                            selected=None,
                            reason=None,
                        )
                    self.clear_candidates(existing.acquisition_id)
            self._occurrences[occurrence.key] = occurrence
            added.append(occurrence)
        return OccurrenceReport(added=added, skipped=skipped)

    def occurrences(
        self, status: State | None = None, limit: int | None = None
    ) -> list[WantedOccurrence]:
        rows = [
            occurrence
            for occurrence in self._occurrences.values()
            if status is None or occurrence.status is status
        ]
        return rows if limit is None else rows[:limit]

    def occurrence(self, key: str) -> WantedOccurrence | None:
        return self._occurrences.get(key)

    def set_occurrence_status(
        self,
        key: str,
        status: State,
        *,
        reason: str | None = None,
        imported_path: str | None = None,
    ) -> None:
        occurrence = self._occurrences[key]
        self._occurrences[key] = replace(
            occurrence,
            status=status,
            reason=reason,
            imported_path=imported_path
            if imported_path is not None
            else occurrence.imported_path,
        )

    def set_occurrence_track(self, key: str, track: Track) -> None:
        occurrence = self._occurrences.get(key)
        if occurrence is None:
            return
        updated = replace(occurrence, track=track).grouped()
        self._occurrences[key] = updated
        self._ensure_acquisition(updated)

    def complete_occurrence(
        self, key: str, imported_path: str, *, satisfied_by: str | None = None
    ) -> None:
        occurrence = self._occurrences[key]
        self._occurrences[key] = replace(
            occurrence,
            status=State.COMPLETE,
            imported_path=imported_path,
            reason=None,
            satisfied_by=satisfied_by or key,
        )

    def satisfy(
        self, keys: Iterable[str], imported_path: str, *, by: str | None = None
    ) -> None:
        keys = list(keys)
        satisfying = by or (keys[0] if keys else None)
        for key in keys:
            self.complete_occurrence(key, imported_path, satisfied_by=satisfying)

    def upsert_acquisition(self, acquisition: Acquisition) -> Acquisition:
        self._acquisitions[acquisition.id] = acquisition
        return acquisition

    def acquisition(self, identifier: str) -> Acquisition | None:
        return self._acquisitions.get(identifier)

    def acquisitions(self, state: State | None = None) -> list[Acquisition]:
        return [
            acquisition
            for acquisition in self._acquisitions.values()
            if state is None or acquisition.state is state
        ]

    def set_acquisition_state(
        self, identifier: str, state: State, *, reason: str | None = None
    ) -> None:
        acquisition = self._acquisitions[identifier]
        self._acquisitions[identifier] = replace(
            acquisition, state=state, reason=reason
        )

    def select_release(self, identifier: str, release: Release | None) -> None:
        acquisition = self._acquisitions[identifier]
        self._acquisitions[identifier] = replace(acquisition, selected=release)

    def record_attempt(self, identifier: str) -> int:
        acquisition = self._acquisitions[identifier]
        attempts = acquisition.attempts + 1
        self._acquisitions[identifier] = replace(acquisition, attempts=attempts)
        return attempts

    def add_candidate(self, candidate: Candidate) -> None:
        key = (candidate.acquisition_id, candidate.identity)
        previous = self._candidates.get(key)
        if previous is not None:
            candidate = replace(
                candidate, attempts=previous.attempts + candidate.attempts
            )
        self._candidates[key] = candidate

    def candidates(self, acquisition_id: str) -> list[Candidate]:
        return [
            candidate
            for (owner, _), candidate in self._candidates.items()
            if owner == acquisition_id
        ]

    def clear_candidates(self, acquisition_id: str) -> None:
        for key in [
            key for key in self._candidates if key[0] == acquisition_id
        ]:
            del self._candidates[key]

    def record_torrent(self, torrent: TorrentRecord) -> None:
        self._torrents[torrent.info_hash] = torrent

    def torrent(self, info_hash: str) -> TorrentRecord | None:
        return self._torrents.get(info_hash)

    def torrents(self, acquisition_id: str | None = None) -> list[TorrentRecord]:
        return [
            torrent
            for torrent in self._torrents.values()
            if acquisition_id is None or torrent.acquisition_id == acquisition_id
        ]

    def remove_torrent(self, info_hash: str) -> None:
        self._torrents.pop(info_hash, None)

    def _ensure_acquisition(self, occurrence: WantedOccurrence) -> None:
        assert occurrence.acquisition_id is not None
        fresh = Acquisition.for_occurrence(occurrence)
        existing = self._acquisitions.get(fresh.id)
        if existing is None:
            self._acquisitions[fresh.id] = fresh
            return
        self._acquisitions[fresh.id] = replace(
            existing,
            kind=fresh.kind,
            title=fresh.title,
            artist=fresh.artist,
            album=fresh.album,
            year=fresh.year,
            platform=fresh.platform,
            native_id=fresh.native_id,
            alternate_albums=fresh.alternate_albums,
        )


_ACTIVE_OR_DONE = frozenset(
    {State.PENDING, State.SEARCHING, State.DOWNLOADING, State.IMPORTING, State.COMPLETE}
)


_COLUMNS = (
    "id, title, artist, album, track_number, duration_seconds, collection, track_total"
)

_V2_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS acquisitions ("
    "id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,"
    "title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT, year INTEGER,"
    "platform TEXT, native_id TEXT, state TEXT NOT NULL,"
    "attempts INTEGER NOT NULL DEFAULT 0, selected_json TEXT, reason TEXT,"
    "seq INTEGER NOT NULL, alternate_albums_json TEXT)",
    "CREATE INDEX IF NOT EXISTS acquisitions_seq ON acquisitions(seq)",
    "CREATE TABLE IF NOT EXISTS wanted ("
    "key TEXT PRIMARY KEY, kind TEXT NOT NULL, platform TEXT NOT NULL,"
    "native_id TEXT NOT NULL, album_group TEXT, acquisition_id TEXT,"
    "collection TEXT, position INTEGER, source_url TEXT, status TEXT NOT NULL,"
    "imported_path TEXT, reason TEXT, satisfied_by TEXT, track_json TEXT NOT NULL,"
    "seq INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS wanted_seq ON wanted(seq)",
    "CREATE TABLE IF NOT EXISTS candidates ("
    "acquisition_id TEXT NOT NULL, identity TEXT NOT NULL,"
    "release_json TEXT NOT NULL, score REAL NOT NULL DEFAULT 0,"
    "selected INTEGER NOT NULL DEFAULT 0, reason TEXT,"
    "attempts INTEGER NOT NULL DEFAULT 0, seq INTEGER NOT NULL,"
    "PRIMARY KEY (acquisition_id, identity))",
    "CREATE TABLE IF NOT EXISTS torrents ("
    "info_hash TEXT PRIMARY KEY, acquisition_id TEXT NOT NULL,"
    "save_path TEXT NOT NULL, state TEXT NOT NULL, content_path TEXT,"
    "progress REAL, name TEXT, error TEXT, added_at TEXT, updated_at TEXT)",
)

_LEGACY_STATUS = {
    "PENDING": State.PENDING,
    "COMPLETE": State.COMPLETE,
    "FAILED": State.FAILED,
}


@_synchronized_public_methods
class SqliteQueue(Queue):
    def __init__(self, path: Path) -> None:
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists() and path.stat().st_size > 0
        # The acquisition runner uses one queue from several worker threads.
        # Python's thread-affinity check only rejects a *different* thread
        # touching the connection; the lock above serializes actual access.
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS tracks ("
            "id TEXT PRIMARY KEY, "
            "title TEXT NOT NULL, "
            "artist TEXT NOT NULL, "
            "album TEXT NOT NULL, "
            "track_number INTEGER, "
            "duration_seconds INTEGER, "
            "status TEXT NOT NULL, "
            "reason TEXT, "
            "collection TEXT, "
            "track_total INTEGER)"
        )
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(tracks)")}
        for name, kind in (("collection", "TEXT"), ("track_total", "INTEGER")):
            if name not in columns:
                # queue database from an older version
                self._db.execute(f"ALTER TABLE tracks ADD COLUMN {name} {kind}")
                self._db.commit()

        if self._schema_version() is None:
            self._migrate(path, existed=existed)
        self._ensure_acquisition_columns()

    # -- schema / migration ---------------------------------------------
    def _ensure_acquisition_columns(self) -> None:
        """Add columns introduced after schema v2 to existing databases."""

        columns = {
            row[1]
            for row in self._db.execute("PRAGMA table_info(acquisitions)")
        }
        with self._db:
            if "alternate_albums_json" not in columns:
                self._db.execute(
                    "ALTER TABLE acquisitions ADD COLUMN alternate_albums_json TEXT"
                )
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
    def _schema_version(self) -> int | None:
        try:
            row = self._db.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        return int(row[0]) if row else None

    def _legacy_row_count(self) -> int:
        return int(
            self._db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        )

    def _migrate(self, path: Path, *, existed: bool) -> None:
        if self._legacy_row_count() and existed:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
            backup = path.with_name(f"{path.name}.v1-{stamp}.bak")
            self._db.close()
            shutil.copy2(path, backup)
            self._db = sqlite3.connect(path, check_same_thread=False)

        with self._db:
            for statement in _V2_SCHEMA:
                self._db.execute(statement)
            for row in self._db.execute(
                "SELECT id, title, artist, album, track_number, duration_seconds,"
                " status, reason, collection, track_total FROM tracks ORDER BY rowid"
            ).fetchall():
                self._import_legacy_row(row)
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _import_legacy_row(self, row: tuple[Any, ...]) -> None:
        (
            track_id,
            title,
            artist,
            album,
            track_number,
            duration_seconds,
            status,
            reason,
            collection,
            track_total,
        ) = row
        platform, native_id = _split_legacy_id(track_id)
        track = Track(
            id=track_id,
            title=title,
            artist=artist,
            album=album,
            track_number=track_number,
            duration_seconds=duration_seconds,
            collection=collection,
            track_total=track_total,
            platform=platform,
            native_id=native_id,
        )
        occurrence = WantedOccurrence.direct(track).grouped()
        state = _LEGACY_STATUS.get(status, State.PENDING)
        occurrence = replace(occurrence, status=state, reason=reason)
        self._insert_occurrence(occurrence)
        self._insert_acquisition(Acquisition.for_occurrence(occurrence))

    # -- legacy track API ------------------------------------------------
    def add(self, tracks: list[Track]) -> AddedReport:
        added: list[Track] = []
        skipped: list[Track] = []
        with self._db:
            for track in tracks:
                row = self._db.execute(
                    "SELECT status FROM tracks WHERE id = ?", (track.id,)
                ).fetchone()
                if row and row[0] in (Status.PENDING.name, Status.COMPLETE.name):
                    skipped.append(track)
                    continue
                self._db.execute(
                    "INSERT INTO tracks (id, title, artist, album, track_number, duration_seconds, status, reason, collection, track_total)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(id) DO UPDATE SET status = excluded.status,"
                    " title = excluded.title, artist = excluded.artist,"
                    " album = excluded.album, track_number = excluded.track_number,"
                    " duration_seconds = excluded.duration_seconds,"
                    " reason = excluded.reason, collection = excluded.collection,"
                    " track_total = excluded.track_total",
                    (
                        track.id,
                        track.title,
                        track.artist,
                        track.album or "",
                        track.track_number,
                        track.duration_seconds,
                        Status.PENDING.name,
                        None,
                        track.collection,
                        track.track_total,
                    ),
                )
                added.append(track)
        return AddedReport(added=added, skipped=skipped)

    def pending(self, limit: int | None = None) -> list[Track]:
        query = f"SELECT {_COLUMNS} FROM tracks WHERE status = ? ORDER BY rowid"
        parameters: list = [Status.PENDING.name]
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        return [
            Track(
                id=row[0],
                title=row[1],
                artist=row[2],
                album=row[3],
                track_number=row[4],
                duration_seconds=row[5],
                collection=row[6],
                track_total=row[7],
            )
            for row in self._db.execute(query, parameters)
        ]

    def complete(self, track: Track) -> None:
        with self._db:
            self._db.execute(
                "UPDATE tracks SET status = ? WHERE id = ?",
                (Status.COMPLETE.name, track.id),
            )

    def fail(self, track: Track, reason: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE tracks SET status = ?, reason = ? WHERE id = ?",
                (Status.FAILED.name, reason, track.id),
            )

    def requeue_failed(self) -> int:
        with self._db:
            cursor = self._db.execute(
                "UPDATE tracks SET status = ?, reason = NULL WHERE status = ?",
                (Status.PENDING.name, Status.FAILED.name),
            )
        return cursor.rowcount

    # -- acquisition API -------------------------------------------------
    def add_occurrences(
        self, occurrences: Iterable[WantedOccurrence]
    ) -> OccurrenceReport:
        added: list[WantedOccurrence] = []
        skipped: list[WantedOccurrence] = []
        with self._db:
            for occurrence in _disambiguate_collisions(occurrences):
                self._insert_acquisition(Acquisition.for_occurrence(occurrence))
                existing = self._occurrence(occurrence.key)
                if existing is not None and existing.status in _ACTIVE_OR_DONE:
                    skipped.append(existing)
                    continue
                if existing is not None:
                    occurrence = replace(
                        occurrence,
                        status=State.PENDING,
                        imported_path=None,
                        reason=None,
                        satisfied_by=None,
                    )
                    if existing.acquisition_id:
                        self._db.execute(
                            "UPDATE acquisitions SET state = ?, reason = NULL,"
                            " selected_json = NULL WHERE id = ?",
                            (State.PENDING.value, existing.acquisition_id),
                        )
                        self._db.execute(
                            "DELETE FROM candidates WHERE acquisition_id = ?",
                            (existing.acquisition_id,),
                        )
                self._insert_occurrence(occurrence)
                added.append(occurrence)
        return OccurrenceReport(added=added, skipped=skipped)

    def occurrences(
        self, status: State | None = None, limit: int | None = None
    ) -> list[WantedOccurrence]:
        query = "SELECT * FROM wanted"
        parameters: list[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            parameters.append(status.value)
        query += " ORDER BY seq"
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        return [self._row_to_occurrence(row) for row in self._db.execute(query, parameters)]

    def occurrence(self, key: str) -> WantedOccurrence | None:
        return self._occurrence(key)

    def _occurrence(self, key: str) -> WantedOccurrence | None:
        row = self._db.execute(
            "SELECT * FROM wanted WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else self._row_to_occurrence(row)

    def set_occurrence_status(
        self,
        key: str,
        status: State,
        *,
        reason: str | None = None,
        imported_path: str | None = None,
    ) -> None:
        with self._db:
            if imported_path is None:
                self._db.execute(
                    "UPDATE wanted SET status = ?, reason = ? WHERE key = ?",
                    (status.value, reason, key),
                )
            else:
                self._db.execute(
                    "UPDATE wanted SET status = ?, reason = ?, imported_path = ?"
                    " WHERE key = ?",
                    (status.value, reason, imported_path, key),
                )

    def set_occurrence_track(self, key: str, track: Track) -> None:
        occurrence = self._occurrence(key)
        if occurrence is None:
            return
        updated = replace(occurrence, track=track).grouped()
        with self._db:
            self._db.execute(
                "UPDATE wanted SET track_json = ?, album_group = ?,"
                " acquisition_id = ? WHERE key = ?",
                (
                    json.dumps(_track_to_dict(track)),
                    updated.album_group,
                    updated.acquisition_id,
                    key,
                ),
            )
            self._insert_acquisition(Acquisition.for_occurrence(updated))

    def complete_occurrence(
        self, key: str, imported_path: str, *, satisfied_by: str | None = None
    ) -> None:
        with self._db:
            self._db.execute(
                "UPDATE wanted SET status = ?, imported_path = ?, reason = NULL,"
                " satisfied_by = ? WHERE key = ?",
                (State.COMPLETE.value, imported_path, satisfied_by or key, key),
            )

    def satisfy(
        self, keys: Iterable[str], imported_path: str, *, by: str | None = None
    ) -> None:
        keys = list(keys)
        satisfying = by or (keys[0] if keys else None)
        with self._db:
            for key in keys:
                self._db.execute(
                    "UPDATE wanted SET status = ?, imported_path = ?, reason = NULL,"
                    " satisfied_by = ? WHERE key = ?",
                    (State.COMPLETE.value, imported_path, satisfying, key),
                )

    def upsert_acquisition(self, acquisition: Acquisition) -> Acquisition:
        with self._db:
            existing = self._db.execute(
                "SELECT id FROM acquisitions WHERE key = ?",
                (acquisition.key,),
            ).fetchone()
            selected_json = json.dumps(release_to_dict(acquisition.selected))
            alternates_json = json.dumps(list(acquisition.alternate_albums))
            if existing is not None:
                self._db.execute(
                    "UPDATE acquisitions SET kind = ?, title = ?, artist = ?,"
                    " album = ?, year = ?, platform = ?, native_id = ?,"
                    " state = ?, attempts = ?, selected_json = ?, reason = ?,"
                    " alternate_albums_json = ? WHERE id = ?",
                    (
                        acquisition.kind,
                        acquisition.title,
                        acquisition.artist,
                        acquisition.album,
                        acquisition.year,
                        acquisition.platform,
                        acquisition.native_id,
                        acquisition.state.value,
                        acquisition.attempts,
                        selected_json,
                        acquisition.reason,
                        alternates_json,
                        existing[0],
                    ),
                )
                return acquisition
            seq = self._next_seq("acquisitions")
            self._db.execute(
                "INSERT INTO acquisitions (id, key, kind, title, artist, album,"
                " year, platform, native_id, state, attempts, selected_json,"
                " reason, seq, alternate_albums_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    acquisition.id,
                    acquisition.key,
                    acquisition.kind,
                    acquisition.title,
                    acquisition.artist,
                    acquisition.album,
                    acquisition.year,
                    acquisition.platform,
                    acquisition.native_id,
                    acquisition.state.value,
                    acquisition.attempts,
                    selected_json,
                    acquisition.reason,
                    seq,
                    alternates_json,
                ),
            )
        return acquisition

    def _insert_acquisition(self, acquisition: Acquisition) -> None:
        """Ensure the row exists, refreshing metadata without losing progress."""

        existing = self._db.execute(
            "SELECT id, selected_json FROM acquisitions WHERE key = ?",
            (acquisition.key,),
        ).fetchone()
        if existing is not None:
            self._db.execute(
                "UPDATE acquisitions SET kind = ?, title = ?, artist = ?,"
                " album = ?, year = ?, platform = ?, native_id = ?,"
                " alternate_albums_json = ? WHERE id = ?",
                (
                    acquisition.kind,
                    acquisition.title,
                    acquisition.artist,
                    acquisition.album,
                    acquisition.year,
                    acquisition.platform,
                    acquisition.native_id,
                    json.dumps(list(acquisition.alternate_albums)),
                    existing[0],
                ),
            )
            return
        seq = self._next_seq("acquisitions")
        self._db.execute(
            "INSERT INTO acquisitions (id, key, kind, title, artist, album, year,"
            " platform, native_id, state, attempts, selected_json, reason, seq,"
            " alternate_albums_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                acquisition.id,
                acquisition.key,
                acquisition.kind,
                acquisition.title,
                acquisition.artist,
                acquisition.album,
                acquisition.year,
                acquisition.platform,
                acquisition.native_id,
                acquisition.state.value,
                acquisition.attempts,
                json.dumps(release_to_dict(acquisition.selected)),
                acquisition.reason,
                seq,
                json.dumps(list(acquisition.alternate_albums)),
            ),
        )

    def acquisition(self, identifier: str) -> Acquisition | None:
        row = self._db.execute(
            "SELECT * FROM acquisitions WHERE id = ? OR key = ?",
            (identifier, identifier),
        ).fetchone()
        return None if row is None else self._row_to_acquisition(row)

    def acquisitions(self, state: State | None = None) -> list[Acquisition]:
        query = "SELECT * FROM acquisitions"
        parameters: list[Any] = []
        if state is not None:
            query += " WHERE state = ?"
            parameters.append(state.value)
        query += " ORDER BY seq"
        return [self._row_to_acquisition(row) for row in self._db.execute(query, parameters)]

    def set_acquisition_state(
        self, identifier: str, state: State, *, reason: str | None = None
    ) -> None:
        with self._db:
            self._db.execute(
                "UPDATE acquisitions SET state = ?, reason = ? WHERE id = ?",
                (state.value, reason, identifier),
            )

    def select_release(self, identifier: str, release: Release | None) -> None:
        with self._db:
            self._db.execute(
                "UPDATE acquisitions SET selected_json = ? WHERE id = ?",
                (json.dumps(release_to_dict(release)), identifier),
            )

    def record_attempt(self, identifier: str) -> int:
        with self._db:
            self._db.execute(
                "UPDATE acquisitions SET attempts = attempts + 1 WHERE id = ?",
                (identifier,),
            )
            row = self._db.execute(
                "SELECT attempts FROM acquisitions WHERE id = ?", (identifier,)
            ).fetchone()
        return int(row[0]) if row else 0

    def add_candidate(self, candidate: Candidate) -> None:
        with self._db:
            previous = self._db.execute(
                "SELECT attempts FROM candidates WHERE acquisition_id = ? AND identity = ?",
                (candidate.acquisition_id, candidate.identity),
            ).fetchone()
            seq = self._next_seq("candidates")
            self._db.execute(
                "INSERT INTO candidates (acquisition_id, identity, release_json,"
                " score, selected, reason, attempts, seq)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(acquisition_id, identity) DO UPDATE SET"
                " release_json = excluded.release_json, score = excluded.score,"
                " selected = excluded.selected, reason = excluded.reason,"
                " attempts = excluded.attempts",
                (
                    candidate.acquisition_id,
                    candidate.identity,
                    json.dumps(release_to_dict(candidate.release)),
                    candidate.score,
                    int(candidate.selected),
                    candidate.reason,
                    (previous[0] if previous else 0) + candidate.attempts,
                    seq,
                ),
            )

    def candidates(self, acquisition_id: str) -> list[Candidate]:
        rows = self._db.execute(
            "SELECT acquisition_id, release_json, score, selected, reason, attempts"
            " FROM candidates WHERE acquisition_id = ? ORDER BY seq",
            (acquisition_id,),
        ).fetchall()
        return [
            Candidate(
                acquisition_id=row[0],
                release=release_from_dict(json.loads(row[1])),
                score=row[2],
                selected=bool(row[3]),
                reason=row[4],
                attempts=row[5],
            )
            for row in rows
        ]

    def clear_candidates(self, acquisition_id: str) -> None:
        with self._db:
            self._db.execute(
                "DELETE FROM candidates WHERE acquisition_id = ?",
                (acquisition_id,),
            )

    def record_torrent(self, torrent: TorrentRecord) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO torrents (info_hash, acquisition_id, save_path, state,"
                " content_path, progress, name, error, added_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(info_hash) DO UPDATE SET"
                " acquisition_id = excluded.acquisition_id,"
                " save_path = excluded.save_path, state = excluded.state,"
                " content_path = excluded.content_path,"
                " progress = excluded.progress, name = excluded.name,"
                " error = excluded.error, updated_at = excluded.updated_at",
                (
                    torrent.info_hash,
                    torrent.acquisition_id,
                    torrent.save_path,
                    torrent.state,
                    torrent.content_path,
                    torrent.progress,
                    torrent.name,
                    torrent.error,
                    torrent.added_at,
                    torrent.updated_at,
                ),
            )

    def torrent(self, info_hash: str) -> TorrentRecord | None:
        row = self._db.execute(
            "SELECT * FROM torrents WHERE info_hash = ?", (info_hash,)
        ).fetchone()
        return None if row is None else self._row_to_torrent(row)

    def torrents(self, acquisition_id: str | None = None) -> list[TorrentRecord]:
        query = "SELECT * FROM torrents"
        parameters: list[Any] = []
        if acquisition_id is not None:
            query += " WHERE acquisition_id = ?"
            parameters.append(acquisition_id)
        query += " ORDER BY rowid"
        return [self._row_to_torrent(row) for row in self._db.execute(query, parameters)]

    def remove_torrent(self, info_hash: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM torrents WHERE info_hash = ?", (info_hash,))

    def close(self) -> None:
        self._db.close()

    # -- row helpers -----------------------------------------------------
    def _next_seq(self, table: str) -> int:
        row = self._db.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()
        return int(row[0])

    def _insert_occurrence(self, occurrence: WantedOccurrence) -> None:
        seq = self._next_seq("wanted")
        self._db.execute(
            "INSERT INTO wanted (key, kind, platform, native_id, album_group,"
            " acquisition_id, collection, position, source_url, status,"
            " imported_path, reason, satisfied_by, track_json, seq)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET"
            " status = excluded.status, imported_path = excluded.imported_path,"
            " reason = excluded.reason, satisfied_by = excluded.satisfied_by,"
            " collection = excluded.collection, position = excluded.position,"
            " album_group = excluded.album_group,"
            " acquisition_id = excluded.acquisition_id,"
            " track_json = excluded.track_json",
            (
                occurrence.key,
                occurrence.kind.value,
                occurrence.platform,
                occurrence.native_id,
                occurrence.album_group,
                occurrence.acquisition_id,
                occurrence.collection,
                occurrence.position,
                occurrence.source_url,
                occurrence.status.value,
                occurrence.imported_path,
                occurrence.reason,
                occurrence.satisfied_by,
                json.dumps(_track_to_dict(occurrence.track)),
                seq,
            ),
        )

    @staticmethod
    def _row_to_occurrence(row: tuple[Any, ...]) -> WantedOccurrence:
        # SELECT * column order: key, kind, platform, native_id, album_group,
        # acquisition_id, collection, position, source_url, status,
        # imported_path, reason, satisfied_by, track_json, seq
        return WantedOccurrence(
            key=row[0],
            kind=OccurrenceKind(row[1]),
            platform=row[2],
            native_id=row[3],
            album_group=row[4],
            acquisition_id=row[5],
            collection=row[6],
            position=row[7],
            source_url=row[8],
            status=State(row[9]),
            imported_path=row[10],
            reason=row[11],
            satisfied_by=row[12],
            track=_track_from_dict(json.loads(row[13])),
        )

    @staticmethod
    def _row_to_acquisition(row: tuple[Any, ...]) -> Acquisition:
        # id, key, kind, title, artist, album, year, platform, native_id,
        # state, attempts, selected_json, reason, seq, alternate_albums_json
        return Acquisition(
            id=row[0],
            key=row[1],
            kind=row[2],
            title=row[3],
            artist=row[4],
            album=row[5],
            year=row[6],
            platform=row[7],
            native_id=row[8],
            state=State(row[9]),
            attempts=row[10],
            selected=release_from_dict(json.loads(row[11])) if row[11] else None,
            reason=row[12],
            alternate_albums=tuple(json.loads(row[14]) or ())
            if row[14]
            else (),
        )

    @staticmethod
    def _row_to_torrent(row: tuple[Any, ...]) -> TorrentRecord:
        # info_hash, acquisition_id, save_path, state, content_path,
        # progress, name, error, added_at, updated_at
        return TorrentRecord(
            info_hash=row[0],
            acquisition_id=row[1],
            save_path=row[2],
            state=row[3],
            content_path=row[4],
            progress=row[5],
            name=row[6],
            error=row[7],
            added_at=row[8],
            updated_at=row[9],
        )


def _split_legacy_id(track_id: str) -> tuple[str, str]:
    """Bare ids were Qobuz; ``tidal:``/``deezer:`` keep their platform."""
    if ":" in track_id:
        platform, native_id = track_id.split(":", 1)
        return platform, native_id
    return "qobuz", track_id
