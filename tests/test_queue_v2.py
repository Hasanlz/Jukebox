import hashlib
import sqlite3
import threading

import pytest

from jukebox.domain import Quality, Release, Track
from jukebox.queue import InMemoryQueue, SqliteQueue, retry_occurrences
from jukebox.queue._model import (
    Acquisition,
    Candidate,
    OccurrenceKind,
    State,
    TorrentRecord,
    WantedOccurrence,
    grouping_key,
    release_identity,
)


def track(track_id="t1", **overrides):
    values = dict(
        id=track_id,
        title="Song",
        artist="Artist",
        album="Album",
        track_number=1,
        duration_seconds=180,
        album_artist="Artist",
        platform="qobuz",
        native_id=track_id,
        year=2019,
        disc_number=1,
    )
    values.update(overrides)
    return Track(**values)


def album_track(track_id="t1", number=1, disc=1):
    return WantedOccurrence.album_track(
        track(track_id, track_number=number, disc_number=disc),
        album_native_id="a1",
        album_title="Album",
    )


@pytest.fixture(params=["memory", "sqlite"])
def queue(request, tmp_path):
    if request.param == "memory":
        return InMemoryQueue()
    return SqliteQueue(tmp_path / "queue.sqlite3")


def test_duplicate_playlist_entries_are_distinct_and_both_complete(queue):
    first = WantedOccurrence.playlist_entry(
        track("t1"), playlist_native_id="p1", ordinal=1, playlist_title="Mix"
    )
    second = WantedOccurrence.playlist_entry(
        track("t1"), playlist_native_id="p1", ordinal=2, playlist_title="Mix"
    )

    report = queue.add_occurrences([first, second])

    assert len(report.added) == 2
    assert first.key != second.key
    assert len(queue.occurrences()) == 2

    queue.satisfy([first.key, second.key], "/music/song.flac", by=first.key)
    rows = queue.occurrences(status=State.COMPLETE)
    assert {row.satisfied_by for row in rows} == {first.key}
    assert {row.imported_path for row in rows} == {"/music/song.flac"}


def test_album_and_direct_track_share_one_acquisition(queue):
    album = album_track()
    direct = WantedOccurrence.direct(
        track("t1", album="Album", album_artist="Artist")
    )

    queue.add_occurrences([album, direct])

    assert album.acquisition_id == direct.acquisition_id
    assert len(queue.acquisitions()) == 1
    assert grouping_key(album.track) == grouping_key(direct.track)


def test_statuses_round_trip(queue):
    occurrence = album_track()
    queue.add_occurrences([occurrence])
    assert queue.occurrence(occurrence.key).status is State.PENDING

    for status in (
        State.SEARCHING,
        State.DOWNLOADING,
        State.IMPORTING,
        State.COMPLETE,
    ):
        queue.set_occurrence_status(occurrence.key, status)
        assert queue.occurrence(occurrence.key).status is status

    failed = WantedOccurrence.direct(track("t2"))
    unmatched = WantedOccurrence.direct(track("t3"))
    queue.add_occurrences([failed, unmatched])
    queue.set_occurrence_status(failed.key, State.FAILED, reason="download failed")
    queue.set_occurrence_status(unmatched.key, State.UNMATCHED, reason="no release found")

    assert queue.occurrence(failed.key).reason == "download failed"
    assert queue.occurrence(unmatched.key).reason == "no release found"


def test_insertion_order_is_explicit(queue):
    items = [
        WantedOccurrence.direct(track(f"t{number}")) for number in range(5)
    ]
    queue.add_occurrences(reversed(items))
    assert [row.key for row in queue.occurrences()] == [item.key for item in reversed(items)]


def test_completed_occurrence_is_skipped_and_failed_is_requeued(queue):
    occurrence = WantedOccurrence.direct(track("t1"))
    queue.add_occurrences([occurrence])
    queue.complete_occurrence(occurrence.key, "/music/song.flac")
    skipped = queue.add_occurrences([occurrence])
    assert skipped.added == []
    assert skipped.skipped[0].key == occurrence.key

    other = WantedOccurrence.direct(track("t2"))
    queue.add_occurrences([other])
    queue.set_occurrence_status(other.key, State.FAILED, reason="boom")
    readded = queue.add_occurrences([other])
    assert [row.key for row in readded.added] == [other.key]
    assert queue.occurrence(other.key).status is State.PENDING
    assert queue.occurrence(other.key).reason is None


def test_acquisition_candidate_and_torrent_round_trip(queue):
    occurrence = album_track()
    queue.add_occurrences([occurrence])
    acquisition_id = occurrence.acquisition_id
    acquisition = queue.acquisition(acquisition_id)
    assert acquisition.kind == "album"
    assert acquisition.title == "Album"

    queue.set_acquisition_state(acquisition_id, State.SEARCHING)
    assert queue.acquisition(acquisition_id).state is State.SEARCHING

    release = Release(
        title="Artist - Album (2019) [FLAC 24-96]",
        indexer="Prowlarr",
        info_hash="abc123",
        magnet_url="magnet:?xt=urn:btih:abc123",
        size=1234,
        seeders=12,
        quality=Quality.HIRES_96,
        parsed={"bit_depth": 24, "sample_rate": 96},
    )
    queue.select_release(acquisition_id, release)
    assert queue.acquisition(acquisition_id).selected == release

    queue.record_attempt(acquisition_id)
    queue.record_attempt(acquisition_id)
    assert queue.acquisition(acquisition_id).attempts == 2

    candidate = Candidate(
        acquisition_id=acquisition_id,
        release=release,
        score=0.93,
        selected=True,
    )
    queue.add_candidate(candidate)
    candidates = queue.candidates(acquisition_id)
    assert len(candidates) == 1
    assert candidates[0].release == release
    assert candidates[0].score == 0.93

    torrent = TorrentRecord(
        info_hash="abc123",
        acquisition_id=acquisition_id,
        save_path="/downloads/abc123",
        state="downloading",
        progress=0.5,
    )
    queue.record_torrent(torrent)
    assert queue.torrent("abc123") == torrent
    queue.record_torrent(
        TorrentRecord(
            info_hash="abc123",
            acquisition_id=acquisition_id,
            save_path="/downloads/abc123",
            state="complete",
            progress=1.0,
        )
    )
    assert queue.torrent("abc123").state == "complete"
    assert queue.torrents(acquisition_id) == [queue.torrent("abc123")]
    queue.remove_torrent("abc123")
    assert queue.torrent("abc123") is None


def test_sqlite_queue_reopens_with_identical_state(tmp_path):
    path = tmp_path / "queue.sqlite3"
    first = SqliteQueue(path)
    occurrence = album_track()
    first.add_occurrences([occurrence])
    release = Release(title="Release", info_hash="h", quality=Quality.CD)
    first.select_release(occurrence.acquisition_id, release)
    first.record_torrent(
        TorrentRecord(
            info_hash="h",
            acquisition_id=occurrence.acquisition_id,
            save_path="/downloads/h",
        )
    )
    first.close()

    second = SqliteQueue(path)
    assert second.occurrence(occurrence.key) == occurrence
    assert second.acquisition(occurrence.acquisition_id).selected == release
    assert second.torrent("h") is not None
    second.close()


def test_v1_database_migrates_with_backup_and_no_row_loss(tmp_path):
    path = tmp_path / "queue.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE tracks (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " artist TEXT NOT NULL, album TEXT NOT NULL, track_number INTEGER,"
        " duration_seconds INTEGER, status TEXT NOT NULL, reason TEXT,"
        " collection TEXT, track_total INTEGER)"
    )
    rows = [
        ("100", "Done", "A", "Album", 1, 180, "COMPLETE", None, None, None),
        ("200", "Waiting", "B", "Album", 2, 190, "PENDING", None, None, None),
        ("tidal:300", "Failed", "C", "Album", 3, 200, "FAILED", "download failed", None, None),
    ]
    connection.executemany(
        "INSERT INTO tracks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
    )
    connection.commit()
    connection.close()

    queue = SqliteQueue(path)

    backups = list(tmp_path.glob("queue.sqlite3.v1-*.bak"))
    assert len(backups) == 1
    occurrences = queue.occurrences()
    assert len(occurrences) == 3
    by_native = {row.native_id: row for row in occurrences}
    assert by_native["100"].status is State.COMPLETE
    assert by_native["200"].status is State.PENDING
    assert by_native["300"].status is State.FAILED
    assert by_native["300"].reason == "download failed"
    assert by_native["300"].platform == "tidal"
    assert by_native["100"].platform == "qobuz"
    assert len(queue.acquisitions()) == 3
    # The legacy table is untouched.
    assert queue.pending()[0].id == "200"
    queue.close()

    # Reopening does not migrate a second time.
    again = SqliteQueue(path)
    assert len(again.occurrences()) == 3
    assert len(list(tmp_path.glob("queue.sqlite3.v1-*.bak"))) == 1
    again.close()


def test_occurrence_kinds_have_stable_keys():
    direct = WantedOccurrence.direct(track("t1"))
    album = album_track("t1")
    playlist = WantedOccurrence.playlist_entry(
        track("t1"), playlist_native_id="p1", ordinal=4
    )
    assert direct.kind is OccurrenceKind.TRACK
    assert album.kind is OccurrenceKind.ALBUM_TRACK
    assert playlist.kind is OccurrenceKind.PLAYLIST_ENTRY
    assert direct.key == "track:qobuz:t1"
    assert album.key == "album:qobuz:a1:1:1"
    assert playlist.key == "playlist:qobuz:p1:t1:4"


def test_acquisition_for_occurrence_is_album_and_track_correctly():
    album = Acquisition.for_occurrence(album_track())
    single = WantedOccurrence.direct(track("t9", album=""))
    assert album.kind == "album"
    assert Acquisition.for_occurrence(single).kind == "track"


def test_sqlite_queue_public_methods_are_thread_safe(tmp_path):
    """The runner calls one queue from several acquisition workers.

    ``check_same_thread=False`` alone is not enough without serialization, and
    the default ``check_same_thread=True`` would reject every worker outright.
    """

    queue = SqliteQueue(tmp_path / "threaded.sqlite3")
    wanted = [
        WantedOccurrence.album_track(
            track(f"t{index}", album=f"Album {index}"),
            album_native_id=f"a{index}",
            album_title=f"Album {index}",
        )
        for index in range(8)
    ]
    queue.add_occurrences(wanted)

    errors: list[BaseException] = []
    barrier = threading.Barrier(len(wanted), timeout=5)

    def worker(occurrence: WantedOccurrence) -> None:
        try:
            barrier.wait()
            assert queue.acquisition(occurrence.acquisition_id) is not None
            assert queue.occurrence(occurrence.key) is not None
            queue.record_torrent(
                TorrentRecord(
                    info_hash=hashlib.sha1(
                        occurrence.key.encode()
                    ).hexdigest(),
                    acquisition_id=occurrence.acquisition_id,
                    save_path="/downloads",
                    state="downloading",
                    progress=0.5,
                    added_at="now",
                    updated_at="now",
                )
            )
            queue.acquisition(occurrence.acquisition_id)
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [
        threading.Thread(target=worker, args=(occurrence,))
        for occurrence in wanted
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(queue.torrents()) == len(wanted)
    assert not any(thread.is_alive() for thread in threads)
    queue.close()


def test_candidate_identity_does_not_use_the_ephemeral_download_token():
    # Prowlarr mints a new download link per search.  Using it as the
    # candidate identity reset the attempt count every run, so a dead
    # release was selected forever instead of falling back.
    first = Release(
        title="Album",
        indexer="Kn",
        guid="guid-1",
        torrent_url="http://prowlarr/download?link=first-token",
    )
    second = Release(
        title="Album",
        indexer="Kn",
        guid="guid-1",
        torrent_url="http://prowlarr/download?link=second-token",
    )

    assert release_identity(first) == release_identity(second) == "guid-1"
    hashed = Release(title="Album", guid="guid-1", info_hash="abc")
    assert release_identity(hashed) == "abc"


def test_grouped_recomputes_from_the_current_track():
    original = WantedOccurrence.playlist_entry(
        track("t1", album=None), playlist_native_id="p1", ordinal=1
    )
    enriched_track = track("t1", album="Album", album_artist="Artist")
    stale = type(original)(
        **{
            field: getattr(original, field)
            for field in (
                "key",
                "kind",
                "platform",
                "native_id",
                "collection",
                "position",
                "source_url",
                "status",
                "imported_path",
                "reason",
                "satisfied_by",
            )
        },
        track=enriched_track,
        album_group=None,
        acquisition_id=original.acquisition_id,
    )

    grouped = stale.grouped()

    assert grouped.album_group == grouping_key(enriched_track)
    assert grouped.acquisition_id != original.acquisition_id


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_set_occurrence_track_recomputes_grouping_and_creates_acquisition(
    kind, tmp_path
):
    queue = InMemoryQueue() if kind == "memory" else SqliteQueue(tmp_path / "q.db")
    original_track = track("t1", album=None)
    occurrence = WantedOccurrence.playlist_entry(
        original_track, playlist_native_id="p1", ordinal=1
    )
    queue.add_occurrences([occurrence])
    enriched_track = track(
        "t1", album="Album", album_artist="Artist", track_number=2, disc_number=1
    )

    queue.set_occurrence_track(occurrence.key, enriched_track)

    row = queue.occurrence(occurrence.key)
    assert row.track == enriched_track
    assert row.album_group == grouping_key(enriched_track)
    assert row.acquisition_id == Acquisition.for_occurrence(row).id
    acquisition = queue.acquisition(row.acquisition_id)
    assert acquisition is not None
    assert acquisition.kind == "album"
    if hasattr(queue, "close"):
        queue.close()


def test_album_tracks_with_missing_numbers_and_discs_have_distinct_keys():
    first = WantedOccurrence.album_track(
        track("1", title="Intro", album="Alb", track_number=None, disc_number=None),
        album_native_id="alb1",
    )
    second = WantedOccurrence.album_track(
        track("2", title="Outro", album="Alb", track_number=None, disc_number=None),
        album_native_id="alb1",
    )
    assert first.key != second.key


def test_add_occurrences_disambiguates_colliding_distinct_tracks(queue):
    # Directly constructed occurrences can still share a legacy key when
    # duplicate numbering is present; both distinct tracks must be stored.
    first = WantedOccurrence.album_track(
        track("1", title="Intro", album="Alb", track_number=1, disc_number=1),
        album_native_id="alb1",
    )
    second = WantedOccurrence.album_track(
        track("2", title="Outro", album="Alb", track_number=1, disc_number=1),
        album_native_id="alb1",
    )
    assert first.key == second.key

    report = queue.add_occurrences([first, second])

    assert len(report.added) == 2
    assert len({row.key for row in report.added}) == 2
    assert len(queue.occurrences()) == 2


def test_album_occurrences_for_duplicate_and_missing_disc_numbers_are_distinct():
    from jukebox.intake import IntakeItem, occurrences_for
    from jukebox.domain import Album

    album = Album(id="a1", title="Album", artist="Artist", native_id="a1")
    tracks = [
        track("t1", title="One", album="Album", track_number=1, disc_number=1),
        track("t2", title="One Again", album="Album", track_number=1, disc_number=1),
        track("t3", title="Two", album="Album", track_number=2, disc_number=1),
    ]
    item = IntakeItem(
        url="https://example.test/album/a1",
        platform="qobuz",
        kind="album",
        native_id="a1",
        metadata=album,
        tracks=tracks,
    )

    occurrences = occurrences_for(item)

    assert len({occurrence.key for occurrence in occurrences}) == 3
    assert all(occurrence.acquisition_id for occurrence in occurrences)


def test_upsert_acquisition_replaces_all_fields_in_both_queues(queue):
    queue.upsert_acquisition(
        Acquisition(id="a1", key="k1", title="T", artist="A", kind="album")
    )
    queue.set_acquisition_state("a1", State.SEARCHING, reason="r")
    queue.record_attempt("a1")
    queue.select_release("a1", Release(title="rel", info_hash="a" * 40))

    queue.upsert_acquisition(
        Acquisition(
            id="a1",
            key="k1",
            title="T2",
            artist="A2",
            kind="album",
            alternate_albums=("Comp",),
        )
    )

    got = queue.acquisition("a1")
    assert got.title == "T2"
    assert got.state is State.PENDING
    assert got.attempts == 0
    assert got.reason is None
    assert got.alternate_albums == ("Comp",)
    assert got.selected is None


def test_sqlite_acquisition_alternate_albums_survive_reopen(tmp_path):
    path = tmp_path / "q.sqlite3"
    queue = SqliteQueue(path)
    queue.upsert_acquisition(
        Acquisition(
            id="a1",
            key="k1",
            title="T",
            artist="A",
            kind="album",
            alternate_albums=("Compilation", "Soundtrack"),
        )
    )
    queue.close()

    reopened = SqliteQueue(path)
    try:
        assert reopened.acquisition("a1").alternate_albums == (
            "Compilation",
            "Soundtrack",
        )
    finally:
        reopened.close()


def test_old_v2_database_gains_alternate_albums_column(tmp_path):
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO meta (key, value) VALUES ('schema_version', '2')"
    )
    connection.execute(
        "CREATE TABLE acquisitions ("
        "id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,"
        "title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT, year INTEGER,"
        "platform TEXT, native_id TEXT, state TEXT NOT NULL,"
        "attempts INTEGER NOT NULL DEFAULT 0, selected_json TEXT, reason TEXT,"
        "seq INTEGER NOT NULL)"
    )
    connection.commit()
    connection.close()

    queue = SqliteQueue(path)
    try:
        queue.upsert_acquisition(
            Acquisition(
                id="a1",
                key="k1",
                title="T",
                artist="A",
                kind="album",
                alternate_albums=("Comp",),
            )
        )
        assert queue.acquisition("a1").alternate_albums == ("Comp",)
    finally:
        queue.close()


def test_readding_failed_occurrence_clears_exhausted_candidates(queue):
    occurrence = album_track()
    queue.add_occurrences([occurrence])
    dead = Release(title="dead", info_hash="a" * 40)
    queue.set_occurrence_status(
        occurrence.key, State.FAILED, reason="download failed"
    )
    queue.set_acquisition_state(
        occurrence.acquisition_id, State.FAILED, reason="download failed"
    )
    queue.select_release(occurrence.acquisition_id, dead)
    queue.add_candidate(
        Candidate(
            acquisition_id=occurrence.acquisition_id,
            release=dead,
            reason="download failed",
            attempts=2,
        )
    )

    report = queue.add_occurrences([occurrence])

    assert [row.key for row in report.added] == [occurrence.key]
    row = queue.occurrence(occurrence.key)
    assert row.status is State.PENDING and row.reason is None
    acquisition = queue.acquisition(occurrence.acquisition_id)
    assert acquisition.state is State.PENDING
    assert acquisition.reason is None
    assert acquisition.selected is None
    assert queue.candidates(occurrence.acquisition_id) == []


def test_retry_occurrences_requeues_failed_and_clears_candidates(queue):
    occurrence = album_track()
    queue.add_occurrences([occurrence])
    dead = Release(title="dead", info_hash="a" * 40)
    queue.set_occurrence_status(occurrence.key, State.UNMATCHED, reason="no release")
    queue.set_acquisition_state(occurrence.acquisition_id, State.UNMATCHED)
    queue.select_release(occurrence.acquisition_id, dead)
    queue.add_candidate(
        Candidate(
            acquisition_id=occurrence.acquisition_id,
            release=dead,
            reason="no release",
            attempts=2,
        )
    )

    assert retry_occurrences(queue, [occurrence.key]) == 1

    row = queue.occurrence(occurrence.key)
    assert row.status is State.PENDING and row.reason is None
    assert queue.acquisition(occurrence.acquisition_id).state is State.PENDING
    assert queue.acquisition(occurrence.acquisition_id).selected is None
    assert queue.candidates(occurrence.acquisition_id) == []
