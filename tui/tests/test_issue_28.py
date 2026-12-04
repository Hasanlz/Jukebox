"""Regression tests for issue #28: metadata was parsed as Rich markup.

Track/artist/album/release text comes from remote services and may contain
Rich syntax (``[/]``, ``[b]``).  Passing it straight to ``DataTable`` and
``Static`` made the TUI crash on unbalanced tags or swallow valid ones.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from textual.widgets import DataTable, Static

from jukebox.domain import Track
from jukebox.queue._model import State, WantedOccurrence
from quaver.app import QuaverApp
from quaver.settings import Settings

from tui.tests.test_app import (
    RecordingPlayer,
    add_occurrences,
    make_platform,
)

MARKUP_TRACK = Track(
    id="markup",
    title="[/]",
    artist="[red]A[/blue]",
    album="[b]B",
    track_number=1,
    platform="deezer",
    native_id="markup",
)


def _plain(cell) -> str:
    """Return the literal text of a DataTable cell, Text renderable or not."""
    return getattr(cell, "plain", None) or str(cell)


def test_queue_table_renders_markup_metadata_literally(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    add_occurrences(db, [WantedOccurrence.direct(MARKUP_TRACK)])
    app = QuaverApp(
        settings=Settings(download_dir=str(tmp_path / "music")),
        platforms={"deezer": make_platform()},
        db_path=db,
    )

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.screen
            table = main.query_one("#queue", DataTable)
            # Wait for at least one idle render: this is where markup crashed.
            await pilot.pause()
            assert table.row_count == 2  # acquisition header + occurrence

            cells = [_plain(cell) for cell in table.get_row_at(1)]
            assert "  ↳ [/]" in cells
            assert "[red]A[/blue]" in cells
            assert "[b]B" in cells
            app.exit()

    asyncio.run(scenario())


def test_player_bar_renders_a_markup_title_literally(tmp_path, monkeypatch):
    monkeypatch.setenv("QUAVER_CONFIG_DIR", str(tmp_path / "config"))
    db = tmp_path / "q.sqlite3"
    local = tmp_path / "library" / "track.flac"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"fLaC" + b"\x00" * 64)
    played = WantedOccurrence.direct(MARKUP_TRACK)
    played = replace(
        played, status=State.COMPLETE, imported_path=str(local)
    )
    add_occurrences(db, [played])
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
            # Before the fix this raised textual.markup.MarkupError.
            main._refresh_player()

            now_playing = main.query_one("#now-playing", Static)
            rendered = now_playing.render()
            assert "[/]" in rendered.plain
            assert player.played
            app.exit()

    asyncio.run(scenario())
