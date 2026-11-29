"""Pure planner tests: grouping, dedupe, ordering, completion and --limit."""

from dataclasses import replace

from qobuz_downloader.domain import Track
from qobuz_downloader.queue._model import (
    OccurrenceKind,
    State,
    WantedOccurrence,
    grouping_key,
)
from qobuz_downloader.torrent import AcquisitionPlan, plan


def track(
    track_id: str = "t1",
    *,
    title: str = "Song",
    album: str | None = "Album",
    album_artist: str | None = "Artist",
    artist: str = "Artist",
    number: int = 1,
    year: int | None = 2020,
) -> Track:
    return Track(
        id=track_id,
        title=title,
        artist=artist,
        album=album,
        track_number=number,
        duration_seconds=180,
        album_artist=album_artist,
        platform="qobuz",
        native_id=track_id,
        year=year,
        disc_number=1,
    )


def playlist(entry: Track, *, playlist_id: str = "p1", ordinal: int = 1):
    return WantedOccurrence.playlist_entry(
        entry,
        playlist_native_id=playlist_id,
        ordinal=ordinal,
        playlist_title=f"Playlist {playlist_id}",
    )


def album_track(entry: Track, *, album_id: str = "a1", **kwargs):
    return WantedOccurrence.album_track(
        entry, album_native_id=album_id, album_title="Album", **kwargs
    )


def test_ten_tracks_from_one_album_are_one_album_plan():
    occurrences = [
        album_track(track(f"t{number}", title=f"Track {number}", number=number))
        for number in range(1, 11)
    ]

    plans = plan(occurrences)

    assert len(plans) == 1
    assert isinstance(plans[0], AcquisitionPlan)
    assert plans[0].kind == "album"
    assert plans[0].title == "Album"
    assert plans[0].artist == "Artist"
    assert len(plans[0].occurrences) == 10
    assert plans[0].acquisition.id == occurrences[0].acquisition_id


def test_two_playlists_share_one_album_acquisition():
    first = playlist(track("t1", title="One", number=1), playlist_id="p1", ordinal=1)
    second = playlist(track("t2", title="Two", number=2), playlist_id="p2", ordinal=1)

    plans = plan([first, second])

    assert len(plans) == 1
    assert plans[0].kind == "album"
    assert {occurrence.key for occurrence in plans[0].occurrences} == {
        first.key,
        second.key,
    }


def test_playlist_order_and_position_are_preserved():
    entries = [
        playlist(track("t2", title="Second", number=2), playlist_id="p1", ordinal=1),
        playlist(track("t1", title="First", number=1), playlist_id="p1", ordinal=2),
    ]

    plans = plan(entries)

    assert [occurrence.key for occurrence in plans[0].occurrences] == [
        entry.key for entry in entries
    ]
    assert [occurrence.position for occurrence in plans[0].occurrences] == [1, 2]


def test_single_direct_track_with_album_is_a_track_acquisition():
    occurrence = WantedOccurrence.direct(track("t1", album="Album"))

    plans = plan([occurrence])

    assert len(plans) == 1
    assert plans[0].kind == "track"
    assert plans[0].title == "Song"
    assert plans[0].album == "Album"


def test_single_track_without_album_is_a_track_acquisition():
    occurrence = WantedOccurrence.direct(
        track("t1", title="Loose", album=None, album_artist=None)
    )

    plans = plan([occurrence])

    assert len(plans) == 1
    assert plans[0].kind == "track"
    assert plans[0].title == "Loose"
    assert plans[0].album is None


def test_album_url_with_one_track_is_still_an_album_acquisition():
    occurrence = album_track(track("t1", title="Only", number=1))

    plans = plan([occurrence])

    assert occurrence.kind is OccurrenceKind.ALBUM_TRACK
    assert plans[0].kind == "album"


def test_completed_occurrences_are_skipped_but_reported():
    pending = album_track(track("t1", number=1))
    complete = replace(
        album_track(track("t2", title="Two", number=2)),
        status=State.COMPLETE,
        imported_path="/music/two.flac",
    )

    plans = plan([pending, complete])

    assert len(plans) == 1
    assert [occurrence.key for occurrence in plans[0].occurrences] == [pending.key]
    assert [occurrence.key for occurrence in plans[0].skipped] == [complete.key]

    only_complete = plan([complete])
    assert only_complete == []


def test_limit_truncates_downloads_and_leaves_the_rest_deferred():
    occurrences = [
        album_track(track(f"t{number}", title=f"Track {number}", number=number))
        for number in range(1, 11)
    ]

    plans = plan(occurrences, limit=3)

    assert len(plans) == 1
    assert plans[0].kind == "album"
    assert len(plans[0].occurrences) == 3
    assert len(plans[0].deferred) == 7
    assert [occurrence.key for occurrence in plans[0].occurrences] == [
        occurrence.key for occurrence in occurrences[:3]
    ]


def test_limit_applies_across_distinct_albums_in_input_order():
    first = album_track(track("t1", album="First", number=1), album_id="a1")
    second = album_track(track("t2", album="Second", number=1), album_id="a2")

    plans = plan([first, second], limit=1)

    assert len(plans) == 1
    assert plans[0].title == "First"


def test_explicit_limit_zero_plans_nothing():
    assert plan([album_track(track("t1"))], limit=0) == []


def test_grouping_key_matches_occurrence_album_group():
    occurrence = album_track(track("t1"))
    assert occurrence.album_group == grouping_key(occurrence.track)
