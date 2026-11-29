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
  ``QBITTORRENT_API_KEY``, ``QBITTORRENT_CATEGORY``, ``QBITTORRENT_SAVE_PATH``
* optional ``SPOTIFY_CLIENT_ID`` / ``SPOTIFY_CLIENT_SECRET``

The old Qobuz/Tidal/Deezer streaming environment variables are not read
anywhere in this module.
"""

from __future__ import annotations

import argparse
import inspect
import logging
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from qobuz_downloader.domain import Quality, Release, Track
from qobuz_downloader.deezer._metadata import DeezerMetadata
from qobuz_downloader.intake import (
    IntakeItem,
    IntakeResult,
    MetadataPlatform,
    collect,
)
from qobuz_downloader.lyrics import FallbackLyrics, LrcLib, NetEase
from qobuz_downloader.naming import Naming
from qobuz_downloader.qobuz.metadata import QobuzMetadata
from qobuz_downloader.queue import SqliteQueue
from qobuz_downloader.queue._model import OccurrenceKind, State, WantedOccurrence
from qobuz_downloader.spotify.factory import make_spotify
from qobuz_downloader.tidal.metadata import TidalMetadata
from qobuz_downloader.torrent import (
    DEFAULT_CATEGORIES,
    AcquisitionRunner,
    ImportedTrack,
    IndexerError,
    LibraryImporter,
    LiveTorznab,
    ProgressEvent,
    QBittorrentClient,
    QBittorrentConfig,
    choose,
    parse_release,
    plan,
    redact,
    search_queries,
)
from qobuz_downloader.torrent._match import CandidateCache, Selection

log = logging.getLogger("qobuz_downloader")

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
    )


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


def build_indexer(settings: IndexerSettings) -> LiveTorznab:
    return LiveTorznab(
        settings.url or "",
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

    def safe(self, value: object) -> str:
        return redact(str(value), *self.secrets)

    def out(self, value: object) -> None:
        print(self.safe(value))

    def err(self, value: object) -> None:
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
        if (
            acquisition is not None
            and acquisition.kind == "album"
            and occurrence is not None
            and occurrence.kind is OccurrenceKind.TRACK
        ):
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


def _album_occurrence(
    track: Track,
    *,
    album_id: str,
    album_title: str | None,
    source_url: str,
    position: int,
) -> WantedOccurrence:
    if track.track_number is None:
        # Platforms occasionally omit the number; use the album position so
        # two unnamed tracks cannot collapse onto one queue key.
        track = replace(track, track_number=position)
    return WantedOccurrence.album_track(
        track,
        album_native_id=album_id,
        album_title=album_title,
        source_url=source_url,
    )


def occurrences_for(item: IntakeItem) -> list[WantedOccurrence]:
    """Turn one resolved URL into queue occurrences, preserving provenance."""

    if item.kind == "track":
        if not item.tracks and isinstance(item.metadata, Track):
            return [
                WantedOccurrence.direct(item.metadata, source_url=item.url)
            ]
        return [
            WantedOccurrence.direct(track, source_url=item.url)
            for track in item.tracks
        ]

    if item.kind == "artist" and item.albums:
        occurrences: list[WantedOccurrence] = []
        for group in item.albums:
            album = group.album
            album_id = album.native_id or album.id
            for position, track in enumerate(group.tracks, start=1):
                occurrences.append(
                    _album_occurrence(
                        track,
                        album_id=album_id,
                        album_title=album.title,
                        source_url=item.url,
                        position=position,
                    )
                )
        return occurrences

    if item.kind in {"album", "artist"}:
        album_title = getattr(item.metadata, "title", None)
        return [
            _album_occurrence(
                track,
                album_id=item.native_id,
                album_title=album_title,
                source_url=item.url,
                position=position,
            )
            for position, track in enumerate(item.tracks, start=1)
        ]

    # Playlist: the ordinal is the playlist position, duplicates retained.
    playlist_title = getattr(item.metadata, "title", None)
    return [
        WantedOccurrence.playlist_entry(
            track,
            playlist_native_id=item.native_id,
            ordinal=position,
            playlist_title=playlist_title,
            source_url=item.url,
        )
        for position, track in enumerate(item.tracks, start=1)
    ]


def _enqueue(
    queue: SqliteQueue,
    result: IntakeResult,
    reporter: Reporter,
) -> list[WantedOccurrence]:
    occurrences: list[WantedOccurrence] = []
    per_item: list[tuple[IntakeItem, list[WantedOccurrence]]] = []
    for item in result.items:
        item_occurrences = occurrences_for(item)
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
        prog="qobuz-downloader",
        description=(
            "Find, download and import music from torrent indexers. Spotify,"
            " Qobuz, Deezer and Tidal URLs supply metadata only; nothing is"
            " streamed and no account, login or token is required."
        ),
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
        default=1,
        help="acquisitions to run at once (default: 1)",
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
        "--no-lyrics",
        action="store_true",
        help="do not save .lrc lyric files alongside tracks",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="print rejected candidates and debug logging to stderr",
    )

    service = parser.add_argument_group("service overrides (override environment)")
    service.add_argument("--indexer-url", default=None)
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
    if args.limit is not None and args.limit < 0:
        print("error: --limit cannot be negative", file=sys.stderr)
        return 2

    try:
        indexer_config = indexer_settings(args)
        client_config = client_settings(args)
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

        root = Path(args.dir).expanduser()
        naming = Naming(args.dir_template, args.file_template, root=root)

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
                occurrences.extend(occurrences_for(item))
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

        if args.urls:
            _enqueue(queue, result, reporter)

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
            else Path(tempfile.gettempdir()) / "qobuz-downloader"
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
