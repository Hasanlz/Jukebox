"""Command-line entry point for the torrent acquisition backend.

The command takes one or more Spotify, Qobuz, Deezer or Tidal URLs, reads
their *metadata* (never their audio), plans album/track acquisitions, searches
one Torznab indexer, selects a release and hands it to qBittorrent.  Completed
torrents are imported through the naming/tag/lyrics pipeline.

Configuration is environment-first because flags are meant to override a
deployment, not replace it:

* ``TORRENT_INDEXER_URL``, ``TORRENT_INDEXER_API_KEY``,
  ``TORRENT_INDEXER_CATEGORIES``, ``TORRENT_INDEXER_TIMEOUT``
* ``QBITTORRENT_URL``, ``QBITTORRENT_USERNAME``, ``QBITTORRENT_PASSWORD``,
  ``QBITTORRENT_API_KEY``, ``QBITTORRENT_CATEGORY``, ``QBITTORRENT_SAVE_PATH``,
  ``QBITTORRENT_STALL_TIMEOUT``, ``QBITTORRENT_COMPLETION_TIMEOUT``
* optional ``SPOTIFY_CLIENT_ID`` / ``SPOTIFY_CLIENT_SECRET``

The old Qobuz/Tidal/Deezer streaming environment variables are not read
anywhere in this module.
"""

from __future__ import annotations

import argparse
import inspect
import logging
import math
import os
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jukebox import __version__
from jukebox.domain import Quality, Release
from jukebox.deezer._metadata import DeezerMetadata
from jukebox.deezer._search import enrich_occurrences, needs_enrichment
from jukebox.intake import (
    IntakeItem,
    IntakeResult,
    MetadataPlatform,
    collect,
    occurrences_for,
)
from jukebox.lyrics import FallbackLyrics, LrcLib, NetEase
from jukebox.naming import Naming
from jukebox.qobuz.metadata import QobuzMetadata
from jukebox.queue import SqliteQueue, retry_occurrences
from jukebox.queue._model import (
    Acquisition,
    OccurrenceKind,
    State,
    WantedOccurrence,
)
from jukebox.spotify.factory import make_spotify
from jukebox.tidal.metadata import TidalMetadata
from jukebox.torrent import (
    DEFAULT_CATEGORIES,
    MAX_PARALLEL,
    AcquisitionRunner,
    IndexerError,
    LibraryImporter,
    ProgressEvent,
    QBittorrentClient,
    QBittorrentConfig,
    TorznabIndexer,
    choose,
    diagnose,
    parse_release,
    plan,
    redact,
    search_queries,
    torznab_from_url,
)
from jukebox.torrent._match import (
    MATCH_THRESHOLD,
    CandidateCache,
    Selection,
    _looks_like_pack,
    score_track,
)

log = logging.getLogger("jukebox")

_QUALITIES = {
    "cd": Quality.CD,
    "hires96": Quality.HIRES_96,
    "hires": Quality.HIRES_192,
}
_QUALITY_NAMES = {
    Quality.LOSSY: "lossy",
    Quality.CD: "cd",
    Quality.HIRES_96: "hires96",
    Quality.HIRES_192: "hires",
}
_NO_RELEASE = "no release found"

ENV_INDEXER_URL = "TORRENT_INDEXER_URL"
ENV_INDEXER_API_KEY = "TORRENT_INDEXER_API_KEY"
ENV_INDEXER_CATEGORIES = "TORRENT_INDEXER_CATEGORIES"
ENV_INDEXER_TIMEOUT = "TORRENT_INDEXER_TIMEOUT"
ENV_QBIT_URL = "QBITTORRENT_URL"
ENV_QBIT_USERNAME = "QBITTORRENT_USERNAME"
ENV_QBIT_PASSWORD = "QBITTORRENT_PASSWORD"
ENV_QBIT_API_KEY = "QBITTORRENT_API_KEY"
ENV_QBIT_CATEGORY = "QBITTORRENT_CATEGORY"
ENV_QBIT_SAVE_PATH = "QBITTORRENT_SAVE_PATH"
ENV_QBIT_STALL_TIMEOUT = "QBITTORRENT_STALL_TIMEOUT"
ENV_QBIT_COMPLETION_TIMEOUT = "QBITTORRENT_COMPLETION_TIMEOUT"

#: Stop waiting on a torrent after this long without a completed piece and
#: move on to the next candidate.  Zero disables the check.
DEFAULT_STALL_TIMEOUT = 300.0
#: Hard cap on one torrent's wall-clock download time.
DEFAULT_COMPLETION_TIMEOUT = 3600.0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IndexerSettings:
    url: str | None
    api_key: str | None
    categories: tuple[str, ...] = DEFAULT_CATEGORIES
    timeout: float = 30.0


@dataclass(frozen=True, slots=True)
class ClientSettings:
    url: str | None
    username: str | None
    password: str | None
    api_key: str | None
    category: str | None
    save_path: str | None
    stall_timeout: float = DEFAULT_STALL_TIMEOUT
    completion_timeout: float = DEFAULT_COMPLETION_TIMEOUT


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _pick(
    flag: str | None, variable: str, environ: Mapping[str, str]
) -> str | None:
    """A flag wins over the environment; an empty value means unset."""

    return _text(flag) or _text(environ.get(variable))


def _quality(value: str) -> Quality:
    if value not in _QUALITIES:
        raise ValueError(
            f"unknown quality {value!r} (choose from cd, hires96, hires)"
        )
    return _QUALITIES[value]


def indexer_settings(
    args: argparse.Namespace, environ: Mapping[str, str] | None = None
) -> IndexerSettings:
    source = os.environ if environ is None else environ
    raw_categories = _pick(
        args.indexer_categories, ENV_INDEXER_CATEGORIES, source
    )
    categories = (
        tuple(part.strip() for part in (raw_categories or "").split(",") if part.strip())
        or DEFAULT_CATEGORIES
    )
    timeout = args.indexer_timeout
    if timeout is None:
        raw_timeout = _text(source.get(ENV_INDEXER_TIMEOUT))
        if raw_timeout is not None:
            try:
                timeout = float(raw_timeout)
            except ValueError:
                raise ValueError(
                    f"{ENV_INDEXER_TIMEOUT} must be a number of seconds"
                ) from None
    if timeout is None:
        timeout = 30.0
    if timeout <= 0:
        raise ValueError("the indexer timeout must be positive")
    return IndexerSettings(
        url=_pick(args.indexer_url, ENV_INDEXER_URL, source),
        api_key=_pick(args.indexer_api_key, ENV_INDEXER_API_KEY, source),
        categories=categories,
        timeout=timeout,
    )


def client_settings(
    args: argparse.Namespace, environ: Mapping[str, str] | None = None
) -> ClientSettings:
    source = os.environ if environ is None else environ
    return ClientSettings(
        url=_pick(args.qbittorrent_url, ENV_QBIT_URL, source),
        username=_pick(args.qbittorrent_username, ENV_QBIT_USERNAME, source),
        password=_pick(args.qbittorrent_password, ENV_QBIT_PASSWORD, source),
        api_key=_pick(args.qbittorrent_api_key, ENV_QBIT_API_KEY, source),
        category=_pick(args.qbittorrent_category, ENV_QBIT_CATEGORY, source),
        save_path=_pick(args.qbittorrent_save_path, ENV_QBIT_SAVE_PATH, source),
        stall_timeout=_seconds(
            args.qbittorrent_stall_timeout,
            ENV_QBIT_STALL_TIMEOUT,
            source,
            default=DEFAULT_STALL_TIMEOUT,
            allow_zero=True,
        ),
        completion_timeout=_seconds(
            args.qbittorrent_completion_timeout,
            ENV_QBIT_COMPLETION_TIMEOUT,
            source,
            default=DEFAULT_COMPLETION_TIMEOUT,
            allow_zero=False,
        ),
    )


def _seconds(
    flag: float | None,
    variable: str,
    environ: Mapping[str, str],
    *,
    default: float,
    allow_zero: bool,
) -> float:
    """Resolve a timeout flag, then its environment variable, then a default."""

    value = flag
    if value is None:
        raw = _text(environ.get(variable))
        if raw is not None:
            try:
                value = float(raw)
            except ValueError:
                raise ValueError(
                    f"{variable} must be a number of seconds"
                ) from None
    if value is None:
        return default
    if not math.isfinite(value):
        raise ValueError(f"{variable} must be a finite number of seconds")
    if value < 0 or (not allow_zero and value <= 0):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{variable} must be {qualifier}")
    return float(value)


def missing_indexer(settings: IndexerSettings) -> list[str]:
    missing: list[str] = []
    if not settings.url:
        missing.append(f"{ENV_INDEXER_URL} (or --indexer-url)")
    if not settings.api_key:
        missing.append(f"{ENV_INDEXER_API_KEY} (or --indexer-api-key)")
    return missing


def missing_client(settings: ClientSettings) -> list[str]:
    missing: list[str] = []
    if not settings.url:
        missing.append(f"{ENV_QBIT_URL} (or --qbittorrent-url)")
    if not settings.api_key:
        if not settings.username:
            missing.append(
                f"{ENV_QBIT_USERNAME} + {ENV_QBIT_PASSWORD}"
                " (or --qbittorrent-username/--qbittorrent-password),"
                f" or {ENV_QBIT_API_KEY} (or --qbittorrent-api-key)"
            )
        elif not settings.password:
            missing.append(
                f"{ENV_QBIT_PASSWORD} (or --qbittorrent-password),"
                f" or {ENV_QBIT_API_KEY} (or --qbittorrent-api-key)"
            )
    return missing


# ---------------------------------------------------------------------------
# Component builders (monkeypatched by offline tests)
# ---------------------------------------------------------------------------


def build_indexer(settings: IndexerSettings) -> TorznabIndexer:
    """One endpoint, or a pool when the setting lists several URLs."""

    return torznab_from_url(
        settings.url,
        settings.api_key or "",
        categories=settings.categories,
        timeout=settings.timeout,
    )


def build_client(settings: ClientSettings) -> QBittorrentClient:
    return QBittorrentClient(
        QBittorrentConfig(
            url=settings.url or "",
            username=settings.username,
            password=settings.password,
            api_key=settings.api_key,
            category=settings.category,
            save_path=settings.save_path,
            stall_timeout=settings.stall_timeout or None,
            completion_timeout=settings.completion_timeout,
        )
    )


def build_platforms(
    environ: Mapping[str, str] | None = None,
) -> dict[str, MetadataPlatform]:
    """Build the four metadata adapters; none needs an account or a login."""

    source = os.environ if environ is None else environ
    return {
        "spotify": make_spotify(env=source),
        "qobuz": QobuzMetadata(),
        "deezer": DeezerMetadata(),
        "tidal": TidalMetadata(),
    }


def build_importer(
    args: argparse.Namespace, naming: Naming
) -> LibraryImporter:
    lyrics = None if args.no_lyrics else FallbackLyrics(LrcLib(), NetEase())
    return LibraryImporter(naming, lyrics=lyrics)


class ParsedIndexer:
    """Attach the release-name parser's quality/fields to every result.

    The Torznab client returns the canonical release fields it can see, but
    quality always comes from the release name (or its categories) and the
    matcher needs the parsed values for the ceiling and lossy rules.
    """

    def __init__(self, indexer: Any) -> None:
        self._indexer = indexer

    def __getattr__(self, name: str) -> Any:
        return getattr(self._indexer, name)

    def search(
        self,
        query: str,
        categories: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[Release]:
        function = self._indexer.search
        kwargs: dict[str, Any] = {}
        try:
            parameters = inspect.signature(function).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "categories" in parameters or any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in parameters.values()
        ):
            kwargs["categories"] = categories
        if "limit" in parameters or any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in parameters.values()
        ):
            kwargs["limit"] = limit
        return [_with_parsed(release) for release in function(query, **kwargs)]


def _with_parsed(release: Release) -> Release:
    parsed = release.parsed or {}
    if release.quality is not None and parsed.get("format"):
        return release
    fields = parse_release(release.title, release)
    merged = {**parsed, **fields.as_dict()}
    return replace(
        release,
        quality=release.quality if release.quality is not None else fields.quality,
        parsed=merged,
    )


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _quality_spec(quality: Quality | None) -> str:
    if quality is Quality.HIRES_192:
        return "24/192"
    if quality is Quality.HIRES_96:
        return "24/96"
    if quality is Quality.CD:
        return "16/44.1"
    if quality is Quality.LOSSY:
        return "MP3"
    return "unknown quality"


def _quality_label(quality: Quality | None) -> str:
    if quality is None:
        return "unknown"
    return _QUALITY_NAMES.get(Quality(quality), _quality_spec(quality))


def _release_spec(release: Release) -> str:
    parsed = release.parsed or {}
    fmt = parsed.get("format")
    depth = parsed.get("bit_depth")
    rate = parsed.get("sample_rate")
    if fmt and depth and rate:
        return f"{fmt} {int(depth)}/{float(rate):g}"
    if fmt:
        return f"{fmt} {_quality_spec(release.quality)}".strip()
    return _quality_spec(release.quality)


def _release_line(release: Release, secrets: tuple[str, ...] = ()) -> str:
    seeders = (
        f"{release.seeders} seeders"
        if release.seeders is not None
        else "seeders unknown"
    )
    indexer = release.indexer or "unknown indexer"
    text = (
        f"{release.title} ({_release_spec(release)}, {seeders},"
        f" from {indexer})"
    )
    return redact(text, *secrets)


def _speed_text(speed: int | None) -> str | None:
    if speed is None:
        return None
    if speed >= 1_000_000:
        return f"{speed / 1_000_000:.1f} MB/s"
    if speed >= 1_000:
        return f"{speed / 1_000:.0f} kB/s"
    return f"{speed} B/s"


def _track_label(occurrence: WantedOccurrence | None, release: Release | None) -> str:
    if occurrence is not None:
        track = occurrence.track
        artist = track.artist or "unknown artist"
        return f"{artist} - {track.title}"
    if release is not None:
        return release.title
    return "unknown"


def _acquisition_label(event: ProgressEvent) -> str:
    acquisition = event.acquisition
    if acquisition is None:
        return "unknown acquisition"
    artist = acquisition.artist or "unknown artist"
    return f"{artist} - {acquisition.title}"


def _uses_album_pack_for_one_track(
    acquisition: Acquisition | None,
    occurrence: WantedOccurrence | None,
    release: Release | None,
) -> bool:
    """True when a lone track or playlist entry was satisfied by an album pack.

    ``acquisition.kind`` cannot answer this.  A lone direct track or playlist
    entry is planned as a "track" acquisition even when the matcher then picks
    an album pack for it, so the selected release is the only evidence that a
    pack was used.  A real album acquisition is never a fallback.
    """

    if acquisition is None or acquisition.kind == "album":
        return False
    if occurrence is None or occurrence.kind not in (
        OccurrenceKind.TRACK,
        OccurrenceKind.PLAYLIST_ENTRY,
    ):
        return False
    if release is None or not release.parsed:
        return False
    if _looks_like_pack(release.parsed):
        return True
    # A pack's track count is often unknown before download, so the release
    # cannot declare itself a pack.  In that case the matcher reaches it as an
    # album: the release does not match the wanted track title, but it does
    # match the named album.  That match path is itself evidence of the
    # fallback; an ordinary single-track release matches the track title.
    return bool(acquisition.album) and (
        score_track(release, acquisition) < MATCH_THRESHOLD
    )


# ---------------------------------------------------------------------------
# Progress reporter
# ---------------------------------------------------------------------------


class Reporter:
    """Print one line per lifecycle event, keeping stderr for progress."""

    def __init__(
        self,
        quality: Quality,
        *,
        allow_better: bool = False,
        secrets: Sequence[str | None] = (),
    ) -> None:
        self.quality = Quality(quality)
        self.allow_better = allow_better
        self.secrets = tuple(secret for secret in secrets if secret)
        self.first_release: dict[str, str] = {}
        # Parallel acquisitions report from worker threads.
        self._lock = threading.RLock()

    def safe(self, value: object) -> str:
        return redact(str(value), *self.secrets)

    def out(self, value: object) -> None:
        with self._lock:
            print(self.safe(value))

    def err(self, value: object) -> None:
        with self._lock:
            print(self.safe(value), file=sys.stderr)

    def __call__(self, event: ProgressEvent) -> None:
        kind = event.kind
        if kind == "searching":
            self.err(f"searching: {_acquisition_label(event)}")
        elif kind == "selected":
            self._selected(event)
        elif kind == "downloading":
            self._downloading(event)
        elif kind == "importing":
            self.err(f"importing: {_acquisition_label(event)}")
        elif kind == "done":
            self._done(event)
        elif kind == "unmatched":
            self.err(
                f"unmatched: {_track_label(event.occurrence, event.release)}"
                f" ({event.reason or _NO_RELEASE})"
            )
        elif kind == "failed":
            self.err(
                f"failed: {_track_label(event.occurrence, event.release)}"
                f" ({event.reason or 'download failed'})"
            )

    def _selected(self, event: ProgressEvent) -> None:
        release = event.release
        if release is None:
            detail = event.message or "reattached to existing torrent"
            self.err(f"selected: {detail}")
            return
        acquisition = event.acquisition
        if acquisition is not None and acquisition.id not in self.first_release:
            self.first_release[acquisition.id] = release.title
        self.err(f"selected: {_release_line(release, self.secrets)}")

    def _downloading(self, event: ProgressEvent) -> None:
        if event.progress is None:
            return
        percent = max(0.0, min(100.0, event.progress * 100.0))
        speed = _speed_text(event.speed)
        suffix = f" ({speed})" if speed else ""
        self.err(f"downloading: {percent:.0f}%{suffix}")

    def _done(self, event: ProgressEvent) -> None:
        quality = event.quality
        if quality is None and event.release is not None:
            quality = event.release.quality
        spec = _quality_spec(quality)
        notes: list[str] = []
        if quality is not None and quality > self.quality:
            note = f"above requested {_quality_label(self.quality)}"
            if self.allow_better:
                note += " (--allow-better)"
            notes.append(note)
        elif quality is not None and quality < self.quality:
            notes.append(f"below requested {_quality_label(self.quality)}")
        release = event.release
        acquisition = event.acquisition
        occurrence = event.occurrence
        if _uses_album_pack_for_one_track(acquisition, occurrence, release):
            notes.append("album pack for a single track")
        if (
            release is not None
            and acquisition is not None
            and self.first_release.get(acquisition.id)
            and self.first_release[acquisition.id] != release.title
        ):
            notes.append("fallback release")
        parts = [spec]
        if release is not None and release.indexer:
            parts.append(f"from {release.indexer}")
        parts.extend(notes)
        label = _track_label(event.occurrence, release)
        self.out(f"done: {label} ({', '.join(parts)})")


# ---------------------------------------------------------------------------
# Intake helpers
# ---------------------------------------------------------------------------


def _enqueue(
    queue: SqliteQueue,
    result: IntakeResult,
    reporter: Reporter,
    *,
    enrich: bool = True,
) -> list[WantedOccurrence]:
    occurrences: list[WantedOccurrence] = []
    per_item: list[tuple[IntakeItem, list[WantedOccurrence]]] = []
    for item in result.items:
        item_occurrences = occurrences_for(item)
        if enrich:
            item_occurrences = enrich_occurrences(item_occurrences)
        if item_occurrences:
            per_item.append((item, item_occurrences))
            occurrences.extend(item_occurrences)

    report = queue.add_occurrences(occurrences)
    added_keys = {occurrence.key for occurrence in report.added}
    for item, item_occurrences in per_item:
        added = sum(
            1 for occurrence in item_occurrences if occurrence.key in added_keys
        )
        if added:
            reporter.out(
                f"queued {added} track(s) from {item.platform} {item.kind}"
            )
    if occurrences and not added_keys and any(
        occurrence.status is not State.COMPLETE for occurrence in report.skipped
    ):
        reporter.err(
            f"resuming: {len(occurrences)} track(s) already queued"
        )
    return occurrences


def _re_enrich_queue(queue: SqliteQueue) -> None:
    """Fill missing metadata on queued occurrences and persist the changes.

    Resume runs do not revisit the source playlists, so rows queued before a
    richer enrichment pass (or without album fields at all) would otherwise
    stay incomplete through import and tagging.  Complete rows are skipped
    entirely.
    """

    incomplete = [
        occurrence
        for occurrence in queue.occurrences()
        if occurrence.status is not State.COMPLETE
        and needs_enrichment(occurrence.track)
    ]
    if not incomplete:
        return
    enriched = enrich_occurrences(incomplete)
    for original, updated in zip(incomplete, enriched):
        if updated.track != original.track:
            queue.set_occurrence_track(original.key, updated.track)


def _print_intake_failures(result: IntakeResult, reporter: Reporter) -> bool:
    failed = False
    for failure in result.failures:
        detail = f": {failure.detail}" if failure.detail else ""
        reporter.err(
            f"unmatched: {failure.url} ({failure.reason}{detail})"
        )
        failed = True
    return failed


# ---------------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------------


def _search_releases(
    indexer: Any, acquisition: Any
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
            identity = (
                release.info_hash
                or release.magnet_url
                or release.torrent_url
                or f"{release.indexer or ''}|{release.title}"
            )
            if identity in seen:
                continue
            seen.add(identity)
            releases.append(release)
    return releases, error


def _dry_run(
    plans: list[Any],
    indexer: Any,
    quality: Quality,
    args: argparse.Namespace,
    reporter: Reporter,
    *,
    total: int = 0,
) -> int:
    matched = 0
    unmatched = 0
    selected_plans = 0
    failed = False

    for item in plans:
        if item.occurrences:
            reporter.err(f"searching: {item.artist} - {item.title}")
        for occurrence in item.skipped:
            reporter.out(
                f"skipped: {occurrence.track.artist} - {occurrence.track.title}"
                " (already imported)"
            )
        if not item.occurrences:
            continue

        releases, error = _search_releases(indexer, item.acquisition)
        selection: Selection = choose(
            releases,
            item.acquisition,
            quality,
            allow_lossy=args.allow_lossy,
            allow_better=args.allow_better,
            min_seeders=args.min_seeders,
        )
        for entry in selection.rejected:
            reporter.err(
                f"rejected: {entry.release.title}"
                f" ({entry.reason or 'rejected'})"
            )

        if selection.selected:
            selected_plans += 1
            matched += len(item.occurrences)
            reporter.err(
                f"selected: {_release_line(selection.selected[0].release, reporter.secrets)}"
            )
        else:
            reason = error or selection.reason or _NO_RELEASE
            for occurrence in item.occurrences:
                reporter.err(
                    f"unmatched: {occurrence.track.artist} -"
                    f" {occurrence.track.title} ({reason})"
                )
            unmatched += len(item.occurrences)
            if error:
                failed = True

    skipped = sum(len(item.skipped) for item in plans)
    planned = sum(len(item.occurrences) for item in plans)
    deferred = max(0, total - planned)
    reporter.out(
        f"summary: {matched} selected in {selected_plans} acquisition(s),"
        f" {unmatched} unmatched, {skipped} skipped, {deferred} deferred"
    )
    if deferred:
        reporter.out(f"deferred: {deferred} track(s) left pending for a re-run")
    return 1 if (failed or unmatched) else 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jukebox",
        description=(
            "Find, download and import music from torrent indexers. Spotify,"
            " Qobuz, Deezer and Tidal URLs supply metadata only; nothing is"
            " streamed and no account, login or token is required."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"jukebox {__version__}",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help=(
            "Spotify, Qobuz, Deezer or Tidal track, album, artist or playlist"
            " URLs (omit to resume the persisted queue)"
        ),
    )
    parser.add_argument(
        "--dir", default=".", help="library directory (default: current directory)"
    )
    parser.add_argument(
        "--db", default=None, help="queue database path (default: <dir>/.queue.sqlite3)"
    )
    parser.add_argument(
        "--dir-template",
        default="",
        help=(
            "directory layout; placeholders: {artist}, {album}, {collection},"
            " {title}, {tracknumber}, {disc}, {year} (default: album or"
            " playlist name; no subdirectory for a single track)"
        ),
    )
    parser.add_argument(
        "--file-template", default="{tracknumber}. {title} - {artist}"
    )
    parser.add_argument(
        "--quality",
        default="hires",
        choices=sorted(_QUALITIES),
        help=(
            "quality ceiling: cd, hires96 or hires (default: hires)"
        ),
    )
    parser.add_argument(
        "--allow-lossy",
        action="store_true",
        help="allow an MP3 release when no lossless copy exists",
    )
    parser.add_argument(
        "--allow-better",
        action="store_true",
        help=(
            "permit a release above the quality ceiling; the completion line"
            " says when this happened"
        ),
    )
    parser.add_argument(
        "--min-seeders",
        type=int,
        default=1,
        help="reject releases with fewer seeders (default: 1)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=(
            "download at most this many tracks this run; the rest stay pending"
            " for a re-run"
        ),
    )
    parser.add_argument(
        "--max-parallel",
        type=int,
        default=3,
        help=(
            "acquisitions to download at once (default: 3; qBittorrent's own"
            f" active-download limit still caps this, maximum: {MAX_PARALLEL})"
        ),
    )
    parser.add_argument(
        "--keep-torrents",
        action="store_true",
        help=(
            "leave completed torrents seeding after import (default: remove"
            " the torrent and its data)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "resolve URLs, search and print the selected release and every"
            " rejection reason; add no torrent and write no files"
        ),
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help=(
            "check the qBittorrent settings that limit download speed and"
            " exit; needs no indexer and no URLs"
        ),
    )
    parser.add_argument(
        "--no-lyrics",
        action="store_true",
        help="do not save .lrc lyric files alongside tracks",
    )
    parser.add_argument(
        "--no-enrich",
        action="store_true",
        help=(
            "do not fill album metadata missing from a playlist with the"
            " public Deezer search (album packs become unpickable)"
        ),
    )
    parser.add_argument(
        "--retry-failed",
        "--reset-attempts",
        dest="retry_failed",
        action="store_true",
        help=(
            "re-queue failed/unmatched rows and clear exhausted candidate"
            " attempts before planning"
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print rejected candidates and debug logging to stderr",
    )

    service = parser.add_argument_group("service overrides (override environment)")
    service.add_argument(
        "--indexer-url",
        default=None,
        help=(
            "Torznab endpoint; separate several per-indexer URLs with"
            " newlines or semicolons"
        ),
    )
    service.add_argument("--indexer-api-key", default=None)
    service.add_argument(
        "--indexer-categories",
        default=None,
        help="comma-separated Torznab categories (default: 3000,3010,3040)",
    )
    service.add_argument("--indexer-timeout", type=float, default=None)
    service.add_argument("--qbittorrent-url", default=None)
    service.add_argument("--qbittorrent-username", default=None)
    service.add_argument("--qbittorrent-password", default=None)
    service.add_argument("--qbittorrent-api-key", default=None)
    service.add_argument("--qbittorrent-category", default=None)
    service.add_argument("--qbittorrent-save-path", default=None)
    service.add_argument(
        "--qbittorrent-stall-timeout",
        type=float,
        default=None,
        help=(
            "seconds without a completed piece before the next release is"
            f" tried; 0 disables (default: {DEFAULT_STALL_TIMEOUT:g})"
        ),
    )
    service.add_argument(
        "--qbittorrent-completion-timeout",
        type=float,
        default=None,
        help=(
            "hard limit in seconds for one torrent; raise it for large"
            f" Hi-Res packs (default: {DEFAULT_COMPLETION_TIMEOUT:g})"
        ),
    )
    return parser


def _check_indexer(indexer: Any) -> None:
    caps = getattr(indexer, "caps", None)
    if callable(caps):
        caps()
        return
    # A minimal fake (or a future indexer without caps) still gets one request
    # so a dead endpoint is reported at startup rather than per acquisition.
    indexer.search("")


def _check_client(client: Any) -> None:
    version = getattr(client, "version", None)
    if callable(version):
        version()


def _close(component: Any) -> None:
    close = getattr(component, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - shutdown is best effort
            pass


def _doctor(client_config: ClientSettings, max_parallel: int) -> int:
    """Print qBittorrent's speed-affecting settings; 1 if something warns."""

    missing = missing_client(client_config)
    if missing:
        for name in missing:
            print(f"error: missing {name}", file=sys.stderr)
        return 2

    client: Any | None = None
    try:
        client = build_client(client_config)
        version = client.version()
        findings = diagnose(client, max_parallel=max_parallel)
    except Exception as error:  # noqa: BLE001 - startup boundary
        print(f"error: cannot check qBittorrent: {error}", file=sys.stderr)
        return 2
    finally:
        if client is not None:
            _close(client)

    origin = getattr(client, "origin", None)
    print(f"qBittorrent {version}" + (f" at {origin}" if origin else ""))
    for finding in findings:
        print(f"{finding.status.upper():5} {finding.label}: {finding.detail}")
    problems = sum(1 for finding in findings if finding.is_problem)
    oks = len(findings) - problems
    print(
        f"summary: {oks} ok, {problems} warning(s);"
        " fix the warnings above to raise throughput"
    )
    return 1 if problems else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    try:
        preferred = _quality(args.quality)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.min_seeders < 0:
        print("error: --min-seeders cannot be negative", file=sys.stderr)
        return 2
    if args.max_parallel < 1:
        print("error: --max-parallel must be at least 1", file=sys.stderr)
        return 2
    if args.max_parallel > MAX_PARALLEL:
        print(
            f"error: --max-parallel must be at most {MAX_PARALLEL}",
            file=sys.stderr,
        )
        return 2
    if args.limit is not None and args.limit < 0:
        print("error: --limit cannot be negative", file=sys.stderr)
        return 2

    try:
        indexer_config = indexer_settings(args)
        client_config = client_settings(args)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.doctor:
        return _doctor(client_config, args.max_parallel)

    root = Path(args.dir).expanduser()
    try:
        naming = Naming(args.dir_template, args.file_template, root=root)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    # Validation happens before any adapter, indexer or metadata request is
    # constructed, so a missing variable fails without touching a URL.
    missing = missing_indexer(indexer_config)
    if missing:
        for name in missing:
            print(f"error: missing {name}", file=sys.stderr)
        return 2
    if not args.dry_run:
        missing = missing_client(client_config)
        if missing:
            for name in missing:
                print(f"error: missing {name}", file=sys.stderr)
            return 2

    secrets = (
        indexer_config.api_key,
        client_config.password,
        client_config.api_key,
    )
    reporter = Reporter(
        preferred, allow_better=args.allow_better, secrets=secrets
    )

    indexer = ParsedIndexer(build_indexer(indexer_config))
    client: Any | None = None
    try:
        try:
            _check_indexer(indexer)
        except Exception as error:  # noqa: BLE001 - startup boundary
            reporter.err(f"error: cannot use the torrent indexer: {error}")
            return 2

        if not args.dry_run:
            client = build_client(client_config)
            try:
                _check_client(client)
            except Exception as error:  # noqa: BLE001 - startup boundary
                reporter.err(f"error: cannot use qBittorrent: {error}")
                return 2

        if args.dry_run and not args.urls:
            reporter.err(
                "nothing to plan for a dry run — pass one or more URLs"
            )
            return 0

        platforms = build_platforms()
        result = (
            collect(args.urls, platforms=platforms) if args.urls else IntakeResult()
        )
        had_error = _print_intake_failures(result, reporter)

        if args.dry_run:
            occurrences: list[WantedOccurrence] = []
            for item in result.items:
                item_occurrences = occurrences_for(item)
                if not args.no_enrich:
                    item_occurrences = enrich_occurrences(item_occurrences)
                occurrences.extend(item_occurrences)
            plans = plan(occurrences, args.limit, include_complete=True)
            code = _dry_run(
                plans,
                indexer,
                preferred,
                args,
                reporter,
                total=len(occurrences),
            )
            return 1 if had_error and code == 0 else code

        db_path = Path(args.db) if args.db else root / ".queue.sqlite3"
        queue = SqliteQueue(db_path)

        if args.retry_failed:
            retried = retry_occurrences(queue)
            if retried:
                reporter.out(f"retry: re-queued {retried} track(s)")

        if args.urls:
            _enqueue(queue, result, reporter, enrich=not args.no_enrich)
        elif not args.no_enrich:
            _re_enrich_queue(queue)

        plans = plan(queue.occurrences(), args.limit, include_complete=True)
        work = [item for item in plans if item.occurrences]
        active = sum(
            1
            for occurrence in queue.occurrences()
            if occurrence.status is not State.COMPLETE
        )
        deferred = max(0, active - sum(len(item.occurrences) for item in work))
        skipped_keys: set[str] = set()
        for item in plans:
            for occurrence in item.skipped:
                if occurrence.key in skipped_keys:
                    continue
                skipped_keys.add(occurrence.key)
                reporter.out(
                    f"skipped: {occurrence.track.artist} -"
                    f" {occurrence.track.title} (already imported)"
                )

        if not work:
            if active:
                reporter.out(
                    f"deferred: {active} track(s) left pending for a re-run"
                )
            else:
                reporter.out("queue is empty — pass URLs to download something")
            return 1 if had_error else 0

        if args.keep_torrents:
            reporter.err("torrents: kept seeding after import (--keep-torrents)")
        else:
            reporter.err("torrents: removed with their data after import")

        importer = build_importer(args, naming)
        download_root = (
            Path(client_config.save_path).expanduser()
            if client_config.save_path
            else Path(tempfile.gettempdir()) / "jukebox"
        )
        runner = AcquisitionRunner(
            indexer,
            choose,
            client,
            importer,
            queue,
            progress=reporter,
            quality=preferred,
            allow_lossy=args.allow_lossy,
            allow_better=args.allow_better,
            min_seeders=args.min_seeders,
            max_parallel=args.max_parallel,
            keep_torrents=args.keep_torrents,
            limit=args.limit,
            download_root=download_root,
        )
        report = runner.run(work)

        if args.verbose:
            seen: set[tuple[str, str]] = set()
            for item in report.plans:
                for candidate in queue.candidates(item.id):
                    if candidate.selected or not candidate.reason:
                        continue
                    identity = (item.id, candidate.identity)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    reporter.err(
                        f"rejected: {candidate.release.title}"
                        f" ({candidate.reason})"
                    )

        reporter.out(
            f"summary: {report.complete_count} done,"
            f" {report.unmatched_count} unmatched,"
            f" {report.failed_count} failed,"
            f" {len(skipped_keys)} skipped, {deferred} deferred"
        )
        if deferred:
            reporter.out(
                f"deferred: {deferred} track(s) left pending for a re-run"
            )
        if report.stopped:
            reporter.err(
                f"stopped: {report.reason}; unprocessed tracks remain queued"
            )
        return 1 if (had_error or report.unmatched or report.failed) else 0
    finally:
        _close(indexer)
        if client is not None:
            _close(client)


if __name__ == "__main__":
    sys.exit(main())
