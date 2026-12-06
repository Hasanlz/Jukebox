"""Offline end-to-end TUI tests with fake platforms, indexer, client and importer."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path

from textual.widgets import DataTable, Input, Select, Static

from jukebox.domain import Album, Quality, Release, Track
from jukebox.intake import FakePlatform
from jukebox.queue import SqliteQueue
from jukebox.queue._model import State, WantedOccurrence
from jukebox.torrent import (
    ImportResult,
    ImportedTrack,
    TorrentComplete,
    TorrentFile,
    TorrentHandle,
    TorrentState,
    TorrentStatus,
)

from quaver.app import MainScreen, QuaverApp
from quaver.player import NullPlayer, PlayerState
from quaver.settings import Settings

TRACK1 = Track(
    id="1",
    title="Song One",
    artist="Artist",
    album="Album",
    track_number=1,
    platform="deezer",
    native_id="1",
)
TRACK2 = Track(
    id="2",
    title="Song Two",
    artist="Artist",
    album="Album",
    track_number=2,
    platform="deezer",
    native_id="2",
)


class SearchPlatform(FakePlatform):
    """A FakePlatform plus the public search methods the search tab calls."""

    def __init__(self, *args, search_tracks=None, search_albums=None, **kwargs):
        super().__init__("deezer", *args, **kwargs)
        self._search_tracks = search_tracks or []
        self._search_albums = search_albums or []

    def search_tracks(self, query: str, limit: int = 50) -> list[Track]:
        self.calls.append(("search_tracks", query))
        return list(self._search_tracks)[:limit]

    def search_albums(self, query: str, limit: int = 25) -> list[Album]:
        self.calls.append(("search_albums", query))
        return list(self._search_albums)[:limit]


class FakeIndexer:
    def __init__(self, release: Release | None = None) -> None:
        self.release = release
        self.queries: list[str] = []
        self.closed = False

    def search(self, query: str, *args, **kwargs) -> list[Release]:
        self.queries.append(query)
        return [] if self.release is None else [self.release]

    def caps(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def release() -> Release:
    return Release(
        title="Artist - Album [FLAC 16-44]",
        indexer="TestIndexer",
        info_hash="a" * 40,
        magnet_url="magnet:?xt=urn:btih:" + "a" * 40,
        size=1024,
        seeders=12,
        peers=2,
        categories=("3000",),
    )


def status(
    info_hash: str,
    *,
    state: TorrentState = TorrentState.COMPLETE,
    progress: float = 1.0,
    speed: int = 0,
    seeders: int = 12,
) -> TorrentStatus:
    return TorrentStatus(
        info_hash=info_hash,
        name="release",
        state=state,
        raw_state=state.value,
        progress=progress,
        bytes_done=int(progress * 1024),
        bytes_total=1024,
        download_speed=speed,
        eta_seconds=0,
        seeds=seeders,
        leechers=0,
        peers=2,
        swarm_seeds=seeders,
        swarm_leechers=0,
        save_path=Path("/tmp"),
        content_path=Path("/tmp/release"),
    )


class FakeClient:
    def __init__(
        self,
        *,
        sequence: list[tuple[TorrentState, float]] | None = None,
        blocking: bool = False,
        info_hash: str = "a" * 40,
    ) -> None:
        self.info_hash = info_hash
        self.sequence = list(sequence or [(TorrentState.COMPLETE, 1.0)])
        self.blocking = blocking
        self.finish = False
        self.pauses: list[str] = []
        self.resumes: list[str] = []
        self.added: list[object] = []
        self.removed: list[str] = []
        self.status_calls = 0

    def add(self, source, **kwargs) -> TorrentHandle:
        self.added.append(source)
        return TorrentHandle(info_hash=self.info_hash, name="release")

    def status(self, info_hash: str) -> TorrentStatus:
        self.status_calls += 1
        if self.blocking and not self.finish:
            return status(
                info_hash,
                state=TorrentState.DOWNLOADING,
                progress=0.5,
                speed=1234,
            )
        if self.sequence:
            state, progress = self.sequence.pop(0)
            if state is not TorrentState.COMPLETE:
                return status(
                    info_hash, state=state, progress=progress, speed=1234
                )
        return status(info_hash)

    def files(self, info_hash: str) -> list[TorrentFile]:
        return [TorrentFile(name="one.flac", size=512, progress=1.0)]

    def remove(self, info_hash: str, *, delete_files: bool = False) -> None:
        self.removed.append(info_hash)

    def pause(self, info_hash: str) -> None:
        self.pauses.append(info_hash)

    def resume(self, info_hash: str) -> None:
        self.resumes.append(info_hash)

    def wait(self, info_hash: str, **kwargs) -> TorrentComplete:
        return TorrentComplete(
            info_hash=info_hash,
            content_path=Path("/tmp/release"),
            save_path=Path("/tmp"),
            name="release",
        )

    def version(self) -> str:
        return "5.0.2"

    def close(self) -> None:
        pass


class FakeImporter:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[list[str]] = []

    def import_torrent(self, complete, occurrences, **kwargs) -> ImportResult:
        self.calls.append([occurrence.key for occurrence in occurrences])
        imported: list[ImportedTrack] = []
        for occurrence in occurrences:
            path = self.root / f"{occurrence.key.replace(':', '_')}.flac"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fLaC" + b"\x00" * 64)
            imported.append(ImportedTrack(occurrence.key, path))
        return ImportResult(imported=tuple(imported))


class RecordingPlayer(NullPlayer):
    def __init__(self) -> None:
        self.state = PlayerState()
        self.played: list[tuple[str, str]] = []

    def play(self, source, label):
        self.played.append((str(source), label))
        self.state = PlayerState(loaded=True, paused=False, label=label)
        self.state.duration = 30.0

    def toggle(self):
        if not self.state.loaded:
            return None
        self.state.paused = not self.state.paused
        return self.state.paused

    def stop(self):
        self.state = PlayerState()


async def wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met before timeout")


def add_occurrences(db_path: Path, occurrences: list[WantedOccurrence]) -> None:
    queue = SqliteQueue(db_path)
    try:
        queue.add_occurrences(occurrences)
    finally:
        queue.close()


def occurrence(track: Track) -> WantedOccurrence:
    return WantedOccurrence.direct(track)


def make_platform() -> SearchPlatform:
    return SearchPlatform(
        tracks={"1": TRACK1, "2": TRACK2},
        albums={"101": Album(id="101", title="Album", artist="Artist", tracks_count=2)},
        album_tracks={"101": [TRACK1, TRACK2]},
        search_tracks=[TRACK1],
        search_albums=[
            Album(id="101", title="Album", artist="Artist", tracks_count=2)
        ],
    )


def test_build_platforms_offers_spotify_for_url_intake():
    from quaver.app import _build_platforms

    assert {"spotify", "deezer", "qobuz", "tidal"} <= set(_build_platforms())


def test_app_starts_without_login_or_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    settings = Settings(download_dir=str(tmp_path / "music"))

    async def scenario():
        app = QuaverApp(settings=settings)
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, MainScreen)
            assert app.screen._worker is None  # not configured yet
            assert app.screen.query_one("#settings")
            app.exit()

    asyncio.run(scenario())


def test_url_preview_shows_item_grouping_and_release_before_queueing(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    indexer = FakeIndexer(release())
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=indexer,
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            url = main.query_one("#url", Input)
            url.value = "https://www.deezer.com/album/101"
            url.focus()
            await pilot.click("#find")
            table = main.query_one("#results", DataTable)
            await wait_for(lambda: table.row_count >= 3)

            kinds = {table.get_row_at(i)[0] for i in range(table.row_count)}
            assert {"Item", "Acquisition", "Selected"} <= kinds
            # Nothing was queued by the preview.
            assert main._queue_table.row_count == 0
            queue = SqliteQueue(db)
            try:
                assert queue.occurrences() == []
            finally:
                queue.close()

            table.focus()
            await pilot.press("enter")
            await wait_for(lambda: main._queue_table.row_count == 3)
            headers = [
                key
                for key in main._row_states
                if key.startswith("acq:")
            ]
            occurrences = [
                key for key in main._row_states if key.startswith("occ:")
            ]
            assert len(headers) == 1
            assert len(occurrences) == 2
            queue = SqliteQueue(db)
            try:
                assert len(queue.occurrences()) == 2
                assert len(queue.acquisitions()) == 1
            finally:
                queue.close()
            app.exit()

    asyncio.run(scenario())


def test_download_button_previews_before_queueing(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            url = main.query_one("#url", Input)
            url.value = "https://www.deezer.com/album/101"
            url.focus()
            await pilot.click("#add")
            table = main.query_one("#results", DataTable)
            await wait_for(lambda: table.row_count >= 3)
            assert main._queue_table.row_count == 0
            # The same URL now has a preview, so Download queues that preview.
            url.value = "https://www.deezer.com/album/101"
            url.focus()
            await pilot.click("#add")
            await wait_for(lambda: main._queue_table.row_count == 3)
            app.exit()

    asyncio.run(scenario())


def test_limit_caps_the_preview_and_the_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    app = QuaverApp(
        settings=Settings(
            download_dir=str(tmp_path / "music"),
            limit=1,
        ),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            assert main is not None
            url = main.query_one("#url", Input)
            url.value = "https://www.deezer.com/album/101"
            url.focus()
            await pilot.click("#find")
            table = main.query_one("#results", DataTable)
            await wait_for(lambda: table.row_count >= 3)

            # The album has two tracks; limit=1 keeps the first only.
            assert len(main._preview_occurrences) == 1

            table.focus()
            await pilot.press("enter")
            await wait_for(lambda: main._queue_table.row_count == 2)
            queue = SqliteQueue(db)
            try:
                assert len(queue.occurrences()) == 1
            finally:
                queue.close()
            app.exit()

    asyncio.run(scenario())


def test_torrent_progress_updates_the_status_line(tmp_path, monkeypatch):
    """Live status events (not just the runner's start event) move the %."""

    from quaver.worker import WorkerEvent

    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    occ = occurrence(TRACK1)
    add_occurrences(db, [occ])
    queue = SqliteQueue(db)
    try:
        queue.set_acquisition_state(occ.acquisition_id, State.DOWNLOADING)
    finally:
        queue.close()
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            main._active_acquisition = occ.acquisition_id
            main._handle_torrent(
                WorkerEvent(
                    kind="torrent",
                    info_hash="b" * 40,
                    torrent_progress=0.42,
                    speed=2048,
                    seeders=5,
                )
            )
            text = str(main.query_one("#now", Static).content)
            assert "42%" in text
            assert "kB/s" in text
            app.exit()

    asyncio.run(scenario())


def test_settings_screen_saves_the_limit(tmp_path, monkeypatch):
    from quaver.login import ServiceSettingsScreen
    from quaver.settings import load as load_settings

    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    app = QuaverApp(settings=Settings(download_dir=str(tmp_path / "music")))

    async def scenario():
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.pause()
            main = app.screen
            main.action_settings()
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ServiceSettingsScreen)
            field = screen.query_one("#limit", Input)
            assert field.value == "0"
            field.value = "3"
            screen.action_save()
            await pilot.pause()
            await wait_for(lambda: app.screen is main)
            assert main._settings.limit == 3
            assert load_settings().limit == 3
            app.exit()

    asyncio.run(scenario())


def test_search_results_can_be_queued(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            search = main.query_one("#search", Input)
            search.value = "artist"
            search.focus()
            await pilot.press("enter")
            table = main.query_one("#results", DataTable)
            await wait_for(lambda: table.row_count == 2)
            assert [table.get_row_at(i)[0] for i in range(2)] == ["Track", "Album"]

            table.focus()
            await pilot.press("enter")
            await wait_for(lambda: main._queue_table.row_count == 2)
            queue = SqliteQueue(db)
            try:
                assert len(queue.occurrences()) == 1
            finally:
                queue.close()
            app.exit()

    asyncio.run(scenario())


def test_worker_completes_imported_occurrences(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])
    client = FakeClient(
        sequence=[
            (TorrentState.DOWNLOADING, 0.5),
            (TorrentState.COMPLETE, 1.0),
        ]
    )
    importer = FakeImporter(tmp_path / "library")
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        client=client,
        importer=importer,
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            await wait_for(
                lambda: main._row_states.get("occ:track:deezer:1") == "complete"
            )
            assert client.added
            assert importer.calls
            # The acquisition row is present and marked complete.
            assert any(
                state == "complete"
                for key, state in main._row_states.items()
                if key.startswith("acq:")
            )
            app.exit()

    asyncio.run(scenario())


def test_hold_pauses_and_resume_continues_the_torrent(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])
    client = FakeClient(blocking=True)
    importer = FakeImporter(tmp_path / "library")
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        client=client,
        importer=importer,
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            await wait_for(lambda: client.status_calls > 0)
            main._hold_occurrence("track:deezer:1")
            await wait_for(lambda: bool(client.pauses))
            assert main._row_states["occ:track:deezer:1"] == "held"
            main._resume_occurrence("track:deezer:1")
            await wait_for(lambda: bool(client.resumes))
            client.finish = True
            await wait_for(
                lambda: main._row_states.get("occ:track:deezer:1") == "complete"
            )
            app.exit()

    asyncio.run(scenario())


def test_global_pause_stops_the_active_torrent(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [occurrence(TRACK1)])
    client = FakeClient(blocking=True)
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        indexer=FakeIndexer(release()),
        client=client,
        importer=FakeImporter(tmp_path / "library"),
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            await wait_for(lambda: client.status_calls > 0)
            main.action_toggle_pause()
            await wait_for(lambda: bool(client.pauses))
            main.action_toggle_pause()
            await wait_for(lambda: bool(client.resumes))
            client.finish = True
            await wait_for(
                lambda: main._row_states.get("occ:track:deezer:1") == "complete"
            )
            app.exit()

    asyncio.run(scenario())


def test_player_only_opens_imported_files(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    local = tmp_path / "library" / "track.flac"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"fLaC" + b"\x00" * 64)
    played = WantedOccurrence.direct(TRACK1)
    played = replace(
        played, status=State.COMPLETE, imported_path=str(local)
    )
    missing = WantedOccurrence.direct(TRACK2)
    add_occurrences(db, [played, missing])
    player = RecordingPlayer()
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        player=player,
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            main._play_occurrence(played.key)
            assert len(player.played) == 1
            assert player.played[0][0] == str(local)
            main._play_occurrence(missing.key)
            assert len(player.played) == 1
            assert not hasattr(main, "_stream_url_for")
            app.exit()

    asyncio.run(scenario())


def test_retry_failed_rows_moves_them_back_to_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    queue = SqliteQueue(db)
    try:
        queue.add_occurrences([occurrence(TRACK1)])
        queue.set_occurrence_status(
            "track:deezer:1",
            State.FAILED,
            reason="no release found",
        )
    finally:
        queue.close()
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            assert main._row_states["occ:track:deezer:1"] == "failed"
            main.action_retry_failed()
            await wait_for(
                lambda: main._row_states.get("occ:track:deezer:1") == "pending"
            )
            app.exit()

    asyncio.run(scenario())


def test_quality_select_persists_the_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    from quaver.settings import load

    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=tmp_path / "q.sqlite3",
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            app.screen.query_one("#quality", Select).value = "cd"
            await pilot.pause()
            assert load().quality == "cd"
            app.exit()

    asyncio.run(scenario())
