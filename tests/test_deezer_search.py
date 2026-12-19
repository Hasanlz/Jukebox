"""Album enrichment from Deezer's public search.

Tracks that arrive without album metadata (Spotify playlist entries, artist
expansions) can only match single-track releases.  The enrichment fills the
missing fields when the search is unambiguous, and must never break intake,
overwrite platform metadata or retry a dead endpoint per track.
"""

import httpx
import pytest

from jukebox.deezer._search import enrich_occurrences
from jukebox.domain import Track
from jukebox.queue._model import WantedOccurrence, grouping_key
from jukebox.torrent import AcquisitionPlan, plan


def track(
    title="In the End",
    artist="Linkin Park",
    album=None,
    duration=216,
    *,
    year=None,
    track_number=None,
    disc_number=None,
    cover_url=None,
    album_artist=None,
    track_id="t1",
):
    return Track(
        id=track_id,
        title=title,
        artist=artist,
        album=album,
        track_number=track_number,
        duration_seconds=duration,
        album_artist=album_artist,
        platform="spotify",
        native_id=track_id,
        year=year,
        disc_number=disc_number,
        cover_url=cover_url,
    )


def occurrence(**kwargs):
    return WantedOccurrence.direct(track(**kwargs))


def row(
    title, artist, album, duration=216, release_date=None, album_id=None
):
    album_payload = {"title": album, "release_date": release_date}
    if album_id is not None:
        album_payload["id"] = album_id
    return {
        "title": title,
        "duration": duration,
        "artist": {"name": artist},
        "album": album_payload,
    }


def client_for(payload, *, calls=None):
    def handler(request):
        if calls is not None:
            calls.append(request.url)
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_missing_album_is_filled_from_the_album_pack():
    client = client_for(
        {
            "data": [
                row("In the End", "Linkin Park", "Hybrid Theory", release_date="2000-10-24"),
            ]
        }
    )
    result = enrich_occurrences([occurrence()], client=client)

    assert result[0].track.album == "Hybrid Theory"
    assert result[0].track.album_artist == "Linkin Park"
    assert result[0].track.year == 2000
    # The occurrence identity must not move: only the track gained fields.
    assert result[0].key == occurrence().key


def test_enriched_playlist_entries_regroup_into_one_album_acquisition():
    client = client_for(
        {
            "data": [
                row("In the End", "Linkin Park", "Hybrid Theory"),
            ]
        }
    )
    first = WantedOccurrence.playlist_entry(
        track(title="In the End", album=None, track_id="t1"),
        playlist_native_id="p1",
        ordinal=1,
        playlist_title="Mix",
    )
    second = WantedOccurrence.playlist_entry(
        track(title="In the End", album=None, track_id="t2"),
        playlist_native_id="p1",
        ordinal=2,
        playlist_title="Mix",
    )

    enriched = enrich_occurrences([first, second], client=client)

    assert [item.track.album for item in enriched] == ["Hybrid Theory", "Hybrid Theory"]
    assert enriched[0].album_group == enriched[1].album_group == grouping_key(enriched[0].track)
    assert enriched[0].acquisition_id == enriched[1].acquisition_id
    plans = plan(enriched)
    assert len(plans) == 1
    assert isinstance(plans[0], AcquisitionPlan)
    assert plans[0].kind == "album"
    assert len(plans[0].occurrences) == 2


def test_complete_track_is_never_looked_up():
    calls = []
    client = client_for({"data": []}, calls=calls)
    original = occurrence(
        album="Meteora",
        year=2003,
        track_number=1,
        disc_number=1,
        cover_url="https://cdn.example/meteora.jpg",
    )

    result = enrich_occurrences([original], client=client)

    assert result[0] is original
    assert calls == []


def test_missing_year_track_disc_and_cover_are_filled_from_album_endpoints():
    calls = []
    payloads = {
        "/search": {
            "data": [
                row(
                    "In the End",
                    "Linkin Park",
                    "Hybrid Theory",
                    duration=216,
                    album_id=99,
                )
            ]
        },
        "/album/99": {
            "id": 99,
            "title": "Hybrid Theory",
            "release_date": "2000-10-24",
            "cover_xl": "https://cdn.example/hybrid-xl.jpg",
            "cover_big": "https://cdn.example/hybrid-big.jpg",
        },
        "/album/99/tracks": {
            "data": [
                {
                    "title": "Papercut",
                    "duration": 185,
                    "artist": {"name": "Linkin Park"},
                    "track_position": 1,
                    "disk_number": 1,
                },
                {
                    "title": "In the End",
                    "duration": 216,
                    "artist": {"name": "Linkin Park"},
                    "track_position": 8,
                    "disk_number": 2,
                },
            ]
        },
    }

    def handler(request):
        calls.append(request.url)
        return httpx.Response(200, json=payloads[request.url.path])

    result = enrich_occurrences(
        [occurrence()],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    enriched = result[0].track
    assert enriched.album == "Hybrid Theory"
    assert enriched.album_artist == "Linkin Park"
    assert enriched.year == 2000
    assert enriched.track_number == 8
    assert enriched.disc_number == 2
    assert enriched.cover_url == "https://cdn.example/hybrid-xl.jpg"
    assert [url.path for url in calls] == [
        "/search",
        "/album/99",
        "/album/99/tracks",
    ]


def test_existing_values_are_not_overwritten_while_missing_ones_are_filled():
    payloads = {
        "/search": {
            "data": [
                row(
                    "In the End",
                    "Linkin Park",
                    "Hybrid Theory",
                    album_id=99,
                )
            ]
        },
        "/album/99": {
            "id": 99,
            "title": "Hybrid Theory",
            "release_date": "2000-10-24",
            "cover_xl": "https://cdn.example/new-cover.jpg",
        },
        "/album/99/tracks": {
            "data": [
                {
                    "title": "In the End",
                    "duration": 216,
                    "artist": {"name": "Linkin Park"},
                    "track_position": 8,
                    "disk_number": 2,
                }
            ]
        },
    }

    def handler(request):
        return httpx.Response(200, json=payloads[request.url.path])

    original = occurrence(
        album="Hybrid Theory",
        year=1999,
        disc_number=1,
        cover_url="https://cdn.example/existing.jpg",
        album_artist="Linkin Park",
    )
    result = enrich_occurrences(
        [original],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    enriched = result[0].track
    assert enriched.album == "Hybrid Theory"
    assert enriched.year == 1999
    assert enriched.disc_number == 1
    assert enriched.cover_url == "https://cdn.example/existing.jpg"
    assert enriched.album_artist == "Linkin Park"
    assert enriched.track_number == 8


def test_other_albums_with_the_same_recording_become_pack_candidates():
    # "New Divide" is on the Transformers soundtrack, the 2009 single and the
    # 2024 Papercuts compilation.  The compilation is the only hi-res source,
    # so it must reach the matcher as an album pack candidate.
    client = client_for(
        {
            "data": [
                row("New Divide", "Linkin Park", "Transformers: Revenge Of The Fallen The Album"),
                row("New Divide", "Linkin Park", "New Divide"),
                row("New Divide", "Linkin Park", "Papercuts"),
            ]
        }
    )

    result = enrich_occurrences(
        [occurrence(title="New Divide", artist="Linkin Park", duration=268)],
        client=client,
    )

    enriched = result[0].track
    assert enriched.album == "Transformers: Revenge Of The Fallen The Album"
    assert "Papercuts" in enriched.alternate_albums
    assert "New Divide" in enriched.alternate_albums
    assert enriched.album not in enriched.alternate_albums


def test_a_cover_or_karaoke_album_is_rejected():
    client = client_for(
        {
            "data": [
                row(
                    "In the End",
                    "Linkin Park",
                    "Karaoke Hits Vol. 3",
                ),
            ]
        }
    )
    result = enrich_occurrences([occurrence()], client=client)
    assert result[0].track.album is None


def test_a_live_take_of_the_song_is_not_an_alternate_album():
    # "Burning Bridges" the studio recording also exists as a live take on a
    # later album.  Offering that album to the matcher would download the
    # live recording in place of the studio one.
    client = client_for(
        {
            "data": [
                row(
                    "Burning Bridges",
                    "Delain",
                    "Apocalypse & Chill",
                    duration=254,
                ),
                row(
                    "Burning Bridges (Live)",
                    "Delain",
                    "Dance with the Devil",
                    duration=261,
                ),
            ]
        }
    )
    wanted = occurrence(title="Burning Bridges", artist="Delain", duration=254)

    result = enrich_occurrences([wanted], client=client)

    enriched = result[0].track
    assert enriched.album == "Apocalypse & Chill"
    assert "Dance with the Devil" not in enriched.alternate_albums


def test_only_a_live_take_available_leaves_the_album_unfilled():
    client = client_for(
        {
            "data": [
                row(
                    "Burning Bridges (Live)",
                    "Delain",
                    "Dance with the Devil",
                    duration=261,
                ),
            ]
        }
    )
    wanted = occurrence(title="Burning Bridges", artist="Delain", duration=254)

    result = enrich_occurrences([wanted], client=client)

    assert result[0].track.album is None
    assert result[0].track.alternate_albums == ()


def test_a_credit_with_several_performers_matches_the_album_artist():
    # Spotify writes "Miley Cyrus, Billy Idol"; Deezer names the album artist
    # only.  Comparing the whole credit (0.67) would drop an exact result.
    client = client_for(
        {
            "data": [
                row(
                    "Night Crawling (feat. Billy Idol)",
                    "Miley Cyrus",
                    "Plastic Hearts",
                    duration=189,
                ),
            ]
        }
    )
    wanted = Track(
        id="t2",
        title="Night Crawling (feat. Billy Idol)",
        artist="Miley Cyrus, Billy Idol",
        duration_seconds=189,
        platform="spotify",
        native_id="t2",
    )

    result = enrich_occurrences([WantedOccurrence.direct(wanted)], client=client)

    assert result[0].track.album == "Plastic Hearts"
    assert result[0].track.album_artist == "Miley Cyrus"


def test_a_different_song_by_the_artist_is_rejected():
    client = client_for(
        {
            "data": [
                row("Numb", "Linkin Park", "Meteora"),
            ]
        }
    )
    result = enrich_occurrences([occurrence()], client=client)
    assert result[0].track.album is None


def test_a_dead_endpoint_is_tried_once_and_intake_continues():
    calls = []

    def handler(request):
        calls.append(request.url)
        raise httpx.ConnectError("no route", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tracks = [occurrence(), WantedOccurrence.direct(track(title="Numb"))]

    result = enrich_occurrences(tracks, client=client)

    assert [item.track.album for item in result] == [None, None]
    assert len(calls) == 1


def test_answers_are_cached_per_artist_and_title():
    calls = []
    client = client_for(
        {"data": [row("In the End", "Linkin Park", "Hybrid Theory")]},
        calls=calls,
    )
    first = occurrence()
    second = occurrence()

    result = enrich_occurrences([first, second], client=client)

    assert result[0].track.album == "Hybrid Theory"
    assert result[1].track.album == "Hybrid Theory"
    assert len(calls) == 1


def test_a_plain_query_rescues_a_title_the_fielded_query_misses():
    # Deezer's fielded syntax returns an empty result set for some ordinary
    # titles ("Haunted" by Evanescence); free text still finds them.
    calls = []

    def handler(request):
        query = request.url.params["q"]
        calls.append(query)
        if query.startswith("artist:"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            json={"data": [row("Haunted", "Evanescence", "Fallen")]},
        )

    result = enrich_occurrences(
        [occurrence(title="Haunted", artist="Evanescence")],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert result[0].track.album == "Fallen"
    assert len(calls) == 2
    assert calls[1] == "Evanescence Haunted"


def test_the_search_asks_for_the_artist_and_track_by_name():
    seen = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json={"data": []})

    enrich_occurrences(
        [occurrence()],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    query = seen[0].params["q"]
    assert 'artist:"Linkin Park"' in query
    assert 'track:"In the End"' in query


@pytest.mark.parametrize(
    "album",
    ("Discovery", "Undercover", "Recovered", "Covered"),
)
def test_markers_are_matched_as_whole_words_not_substrings(album):
    # "cover" is a substring of ordinary album titles; only a standalone
    # marker word means a cover/tribute/karaoke release.
    client = client_for(
        {
            "data": [
                row(
                    "Harder, Better, Faster, Stronger",
                    "Daft Punk",
                    album,
                    duration=224,
                )
            ]
        }
    )
    wanted = occurrence(
        title="Harder, Better, Faster, Stronger",
        artist="Daft Punk",
        duration=224,
    )

    result = enrich_occurrences([wanted], client=client)

    assert result[0].track.album == album


def test_whole_word_markers_are_still_rejected():
    client = client_for(
        {
            "data": [
                row("In the End", "Linkin Park", "Cover Versions"),
            ]
        }
    )
    result = enrich_occurrences([occurrence()], client=client)
    assert result[0].track.album is None

