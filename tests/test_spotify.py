import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from jukebox.domain import Track
from jukebox.intake import collect
from jukebox.spotify import (
    EmbedSpotify,
    SpotifyCredentialsError,
    SpotifyWeb,
    make_spotify,
    parse_spotify,
)

API = "https://api.spotify.com/v1"


def embed_html(entity):
    payload = {"props": {"pageProps": {"state": {"data": {"entity": entity}}}}}
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(payload)}</script></html>"
    )


def embed_client(routes):
    def handler(request):
        for fragment, entity in routes.items():
            if fragment in str(request.url):
                return httpx.Response(200, text=embed_html(entity))
        return httpx.Response(404, text="not found")

    return httpx.Client(transport=httpx.MockTransport(handler))


def web_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def token_response():
    return httpx.Response(200, json={"access_token": "token", "expires_in": 3600})


def web_adapter(client, **kwargs):
    return SpotifyWeb(
        "client-id",
        "client-secret",
        http=client,
        sleep=lambda _seconds: None,
        public_fallback=False,
        **kwargs,
    )


def embed_track(native_id="t1", **overrides):
    values = {
        "id": native_id,
        "uri": f"spotify:track:{native_id}",
        "name": "خاکستر",
        "artists": [{"name": "Hamed Mohammadi"}],
        "duration": 284000,
        "releaseDate": {"isoString": "2020-02-02"},
        "coverArt": {"sources": [{"url": "https://img/t1.jpg", "width": 640}]},
    }
    values.update(overrides)
    return values


def web_track(native_id="t1", **overrides):
    values = {
        "id": native_id,
        "name": "Track One",
        "type": "track",
        "track_number": 3,
        "disc_number": 2,
        "duration_ms": 245000,
        "external_ids": {"isrc": "USRC17607839"},
        "artists": [{"name": "Artist A"}, {"name": "Artist B"}],
        "album": {
            "id": "a1",
            "name": "The Album",
            "release_date": "2021-09-10",
            "total_tracks": 12,
            "artists": [{"name": "Album Artist"}],
            "images": [
                {"url": "https://img/small.jpg", "width": 64},
                {"url": "https://img/large.jpg", "width": 640},
            ],
        },
    }
    values.update(overrides)
    return values


def album_track(native_id, disc, number, **overrides):
    values = {
        "id": native_id,
        "name": f"Track {native_id}",
        "type": "track",
        "disc_number": disc,
        "track_number": number,
        "duration_ms": 180000,
        "artists": [{"name": "Album Artist"}],
    }
    values.update(overrides)
    return values


def test_embed_track_locale_url_through_intake_keeps_non_latin_title():
    client = embed_client({"/embed/track/t1": embed_track()})
    adapter = EmbedSpotify(http=client, sleep=lambda _seconds: None)

    result = collect(
        "https://open.spotify.com/intl-fa/track/t1",
        platforms={"spotify": adapter},
    )

    assert result.failures == []
    track = result.items[0].tracks[0]
    assert track.title == "خاکستر"
    assert track.artist == "Hamed Mohammadi"
    assert track.native_id == "t1"
    assert track.platform == "spotify"
    assert track.duration_seconds == 284
    assert track.year == 2020
    assert track.cover_url == "https://img/t1.jpg"
    assert parse_spotify(
        "https://open.spotify.com/intl-de/track/t1"
    ) == ("track", "t1")


def test_embed_album_expands_every_track_with_number_and_album_context():
    entity = {
        "id": "a1",
        "name": "آلبوم",
        "artists": [{"name": "Album Artist"}],
        "releaseDate": {"isoString": "2019-04-01"},
        "coverArt": {"sources": [{"url": "https://img/a1.jpg", "width": 300}]},
        "trackList": [
            {
                "uri": "spotify:track:e1",
                "title": "یک",
                "subtitle": "Track Artist",
                "duration": 61000,
            },
            {
                "uri": "spotify:track:e2",
                "title": "دو",
                "subtitle": "Track Artist",
                "duration": 62000,
            },
        ],
    }
    adapter = EmbedSpotify(
        http=embed_client({"/embed/album/a1": entity}),
        sleep=lambda _seconds: None,
    )

    result = collect(
        "https://open.spotify.com/album/a1", platforms={"spotify": adapter}
    )

    album = result.items[0].metadata
    assert album.title == "آلبوم"
    assert album.album_artist == "Album Artist"
    assert album.tracks_count == 2
    assert [t.title for t in result.tracks] == ["یک", "دو"]
    assert [t.track_number for t in result.tracks] == [1, 2]
    assert all(t.disc_number == 1 for t in result.tracks)
    assert all(t.track_total == 2 for t in result.tracks)
    assert all(t.album == "آلبوم" for t in result.tracks)


def test_embed_playlist_preserves_order_duplicates_and_skips_unavailable():
    entity = {
        "id": "p1",
        "name": "Mix",
        "trackList": [
            {
                "uri": "spotify:track:t1",
                "title": "One",
                "subtitle": "Artist",
                "duration": 100000,
            },
            {"title": "Local unavailable file"},
            {
                "uri": "spotify:track:t2",
                "title": "Two",
                "subtitle": "Artist",
                "duration": 200000,
            },
            {
                "uri": "spotify:track:t1",
                "title": "One",
                "subtitle": "Artist",
                "duration": 100000,
            },
        ],
    }
    adapter = EmbedSpotify(
        http=embed_client({"/embed/playlist/p1": entity}),
        sleep=lambda _seconds: None,
    )

    result = collect(
        "https://open.spotify.com/playlist/p1", platforms={"spotify": adapter}
    )

    assert result.failures == []
    assert [t.native_id for t in result.tracks] == ["t1", "t2", "t1"]
    assert all(t.collection == "Mix" for t in result.tracks)
    assert result.items[0].metadata.track_count == 4


def long_embed_playlist(count=100):
    return {
        "id": "p1",
        "name": "Long Mix",
        "trackList": [
            {"uri": f"spotify:track:t{index}", "title": "x", "subtitle": "a"}
            for index in range(count)
        ],
    }


class Pager:
    def __init__(self, tracks):
        self.tracks = tracks
        self.calls = []

    def playlist_tracks(self, native_id, *, collection=None):
        self.calls.append((native_id, collection))
        return self.tracks


def public_track(index):
    return Track(
        id=f"p{index}",
        title=f"Track {index}",
        artist="Artist",
        platform="spotify",
        native_id=f"p{index}",
    )


def test_public_entry_maps_album_artists_and_duration():
    from jukebox.spotify._public import track_from_public

    entry = {
        "itemV2": {
            "data": {
                "__typename": "Track",
                "uri": "spotify:track:t1",
                "name": "One",
                "trackNumber": 3,
                "discNumber": 2,
                "trackDuration": {"totalMilliseconds": 123400},
                "artists": {"items": [{"profile": {"name": "A"}}, {"profile": {"name": "B"}}]},
                "albumOfTrack": {
                    "name": "Album",
                    "date": {"isoString": "2001-05-01"},
                    "artists": {"items": [{"profile": {"name": "Album Artist"}}]},
                    "coverArt": {"sources": [{"url": "http://cover", "width": 640}]},
                },
            }
        }
    }

    track = track_from_public(entry, collection="Mix")

    assert track.title == "One"
    assert track.artist == "A, B"
    assert track.album == "Album"
    assert track.album_artist == "Album Artist"
    assert track.track_number == 3
    assert track.disc_number == 2
    assert track.duration_seconds == 123
    assert track.year == 2001
    assert track.collection == "Mix"
    assert track.cover_url == "http://cover"


def test_public_entry_skips_episodes_and_local_files():
    from jukebox.spotify._public import track_from_public

    assert track_from_public({"itemV2": {"data": {"__typename": "Episode"}}}) is None
    assert track_from_public({"itemV2": {"data": {"__typename": "Track", "uri": ""}}}) is None


def test_embed_playlist_at_the_page_limit_warns_when_the_reader_is_missing(caplog):
    class MissingPager:
        def playlist_tracks(self, native_id, *, collection=None):
            raise ModuleNotFoundError("spotapi")

    adapter = EmbedSpotify(
        http=embed_client({"/embed/playlist/p1": long_embed_playlist()}),
        sleep=lambda _seconds: None,
        public=MissingPager(),
    )

    with caplog.at_level("WARNING"):
        result = collect(
            "https://open.spotify.com/playlist/p1", platforms={"spotify": adapter}
        )

    assert len(result.tracks) == 100
    assert "at most 100 tracks" in caplog.text
    assert "big-playlists" in caplog.text
    assert "SPOTIFY_CLIENT_ID" in caplog.text


def test_embed_playlist_pages_past_100_with_the_optional_reader():
    paged = [public_track(index) for index in range(1122)]
    pager = Pager(paged)
    adapter = EmbedSpotify(
        http=embed_client({"/embed/playlist/p1": long_embed_playlist()}),
        sleep=lambda _seconds: None,
        public=pager,
    )

    result = collect(
        "https://open.spotify.com/playlist/p1", platforms={"spotify": adapter}
    )

    assert len(result.tracks) == 1122
    assert result.tracks[0].title == "Track 0"
    assert pager.calls == [("p1", "Long Mix")]


def test_web_track_returns_full_object_fields():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "accounts.spotify.com":
            return token_response()
        assert str(request.url) == f"{API}/tracks/t1"
        return httpx.Response(200, json=web_track())

    adapter = web_adapter(web_client(handler))

    track = adapter.track("t1")

    assert track.id == "t1"
    assert track.native_id == "t1"
    assert track.title == "Track One"
    assert track.artist == "Artist A, Artist B"
    assert track.album == "The Album"
    assert track.album_artist == "Album Artist"
    assert track.year == 2021
    assert track.disc_number == 2
    assert track.track_number == 3
    assert track.track_total == 12
    assert track.duration_seconds == 245
    assert track.isrc == "USRC17607839"
    assert track.cover_url == "https://img/large.jpg"

    # Per-run cache: a second lookup does not hit the API again.
    adapter.track("t1")
    assert len([url for url in calls if "/tracks/t1" in url]) == 1


def test_web_multi_disc_album_carries_disc_and_track_numbers():
    album = {
        "id": "a1",
        "name": "Double Album",
        "album_type": "album",
        "release_date": "2020-01-01",
        "total_tracks": 4,
        "artists": [{"name": "Album Artist"}],
        "images": [{"url": "https://img/a1.jpg", "width": 640}],
        "tracks": {"items": [], "total": 4, "next": None},
    }
    tracks = [
        album_track("d1t1", 1, 1),
        album_track("d1t2", 1, 2),
        album_track("d2t1", 2, 1),
        album_track("d2t2", 2, 2),
    ]

    def handler(request):
        if request.url.host == "accounts.spotify.com":
            return token_response()
        path = urlparse(str(request.url)).path
        if path == "/v1/albums/a1":
            return httpx.Response(200, json=album)
        if path == "/v1/albums/a1/tracks":
            return httpx.Response(
                200, json={"items": tracks, "total": 4, "next": None}
            )
        return httpx.Response(404)

    result = collect(
        "https://open.spotify.com/album/a1",
        platforms={"spotify": web_adapter(web_client(handler))},
    )

    assert result.failures == []
    assert [t.disc_number for t in result.tracks] == [1, 1, 2, 2]
    assert [t.track_number for t in result.tracks] == [1, 2, 1, 2]
    assert all(t.track_total == 4 for t in result.tracks)
    assert all(t.album == "Double Album" for t in result.tracks)
    assert all(t.album_artist == "Album Artist" for t in result.tracks)


def test_web_playlist_1000_plus_tracks_are_ordered_paged_and_duplicated():
    total = 1001
    ids = [f"t{index:04d}" for index in range(1, total + 1)]
    # Make one recording appear twice, at two distinct playlist positions.
    ids[500] = ids[7]

    def page_for(items, offset):
        end = min(offset + 100, total)
        return {
            "items": [{"track": web_track(track_id)} for track_id in items[offset:end]],
            "total": total,
            "next": (
                f"{API}/playlists/p1/tracks?limit=100&offset={end}"
                if end < total
                else None
            ),
        }

    def handler(request):
        if request.url.host == "accounts.spotify.com":
            return token_response()
        path = urlparse(str(request.url)).path
        if path == "/v1/playlists/p1":
            first = page_for(ids, 0)
            return httpx.Response(
                200,
                json={
                    "id": "p1",
                    "name": "Long Mix",
                    "tracks": first,
                },
            )
        if path == "/v1/playlists/p1/tracks":
            offset = int(parse_qs(urlparse(str(request.url)).query).get("offset", [0])[0])
            return httpx.Response(200, json=page_for(ids, offset))
        return httpx.Response(404)

    result = collect(
        "https://open.spotify.com/playlist/p1",
        platforms={"spotify": web_adapter(web_client(handler), max_workers=2)},
    )

    assert result.failures == []
    item = result.items[0]
    assert item.metadata.track_count == total
    assert item.metadata.title == "Long Mix"
    assert len(result.tracks) == total
    assert [track.native_id for track in result.tracks] == ids
    repeated = ids[7]
    positions = [
        index for index, track in enumerate(result.tracks) if track.native_id == repeated
    ]
    assert positions == [7, 500]
    assert all(track.collection == "Long Mix" for track in result.tracks)


def test_web_artist_albums_are_in_release_order_and_tracks_keep_disc_numbers():
    albums_payload = {
        "items": [
            {
                "id": "new",
                "name": "New Album",
                "album_type": "album",
                "release_date": "2021-01-01",
                "total_tracks": 1,
                "artists": [{"name": "The Artist"}],
                "images": [],
            },
            {
                "id": "old",
                "name": "Old Single",
                "album_type": "single",
                "release_date": "2018-01-01",
                "total_tracks": 1,
                "artists": [{"name": "The Artist"}],
                "images": [],
            },
            {
                "id": "mid",
                "name": "Middle EP",
                "album_type": "ep",
                "release_date": "2019-01-01",
                "total_tracks": 1,
                "artists": [{"name": "The Artist"}],
                "images": [],
            },
        ],
        "total": 3,
        "next": None,
    }
    album_bodies = {
        "new": {
            "id": "new",
            "name": "New Album",
            "album_type": "album",
            "release_date": "2021-01-01",
            "total_tracks": 1,
            "artists": [{"name": "The Artist"}],
            "tracks": {
                "items": [album_track("new1", 1, 1)],
                "total": 1,
                "next": None,
            },
        },
        "old": {
            "id": "old",
            "name": "Old Single",
            "album_type": "single",
            "release_date": "2018-01-01",
            "total_tracks": 1,
            "artists": [{"name": "The Artist"}],
            "tracks": {
                "items": [album_track("old1", 1, 1)],
                "total": 1,
                "next": None,
            },
        },
        "mid": {
            "id": "mid",
            "name": "Middle EP",
            "album_type": "ep",
            "release_date": "2019-01-01",
            "total_tracks": 1,
            "artists": [{"name": "The Artist"}],
            "tracks": {
                "items": [album_track("mid1", 1, 1)],
                "total": 1,
                "next": None,
            },
        },
    }

    def handler(request):
        if request.url.host == "accounts.spotify.com":
            return token_response()
        path = urlparse(str(request.url)).path
        if path == "/v1/artists/ar":
            return httpx.Response(
                200, json={"id": "ar", "name": "The Artist"}
            )
        if path == "/v1/artists/ar/albums":
            return httpx.Response(200, json=albums_payload)
        for identifier, body in album_bodies.items():
            if path == f"/v1/albums/{identifier}":
                return httpx.Response(200, json=body)
        return httpx.Response(404)

    result = collect(
        "https://open.spotify.com/artist/ar",
        platforms={"spotify": web_adapter(web_client(handler), max_workers=2)},
    )

    assert result.failures == []
    item = result.items[0]
    assert item.metadata.name == "The Artist"
    assert [group.album.title for group in item.albums] == [
        "Old Single",
        "Middle EP",
        "New Album",
    ]
    assert [track.native_id for track in item.tracks] == ["old1", "mid1", "new1"]
    assert all(track.disc_number == 1 for track in item.tracks)


def test_factory_uses_embed_without_credentials_and_web_with_them():
    assert isinstance(make_spotify(env={}), EmbedSpotify)
    assert isinstance(
        make_spotify(env={"SPOTIFY_CLIENT_ID": "only-id"}), EmbedSpotify
    )
    adapter = make_spotify(
        env={"SPOTIFY_CLIENT_ID": "id", "SPOTIFY_CLIENT_SECRET": "secret"},
        http=embed_client({}),
    )
    assert isinstance(adapter, SpotifyWeb)


def test_missing_client_credentials_fall_back_to_the_public_path():
    # The token endpoint rejects the configured credentials; the same run
    # must continue through the embed page instead of failing.
    handler_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, json={"error": "invalid_client"})
            if request.url.host == "accounts.spotify.com"
            else httpx.Response(200, text=embed_html(embed_track()))
        )
    )
    adapter = make_spotify(
        "bad",
        "bad",
        http=handler_client,
        sleep=lambda _seconds: None,
    )

    track = adapter.track("t1")

    assert track.title == "خاکستر"
    assert track.native_id == "t1"


def test_expired_credentials_on_the_api_also_fall_back():
    calls = {"track": 0}

    def handler(request):
        if request.url.host == "accounts.spotify.com":
            return token_response()
        if "/embed/track/t1" in str(request.url):
            return httpx.Response(200, text=embed_html(embed_track()))
        calls["track"] += 1
        return httpx.Response(401, json={"error": {"status": 401}})

    adapter = make_spotify(
        "id",
        "secret",
        http=web_client(handler),
        sleep=lambda _seconds: None,
    )

    track = adapter.track("t1")

    assert track.title == "خاکستر"
    assert calls["track"] >= 1


def test_429_is_retried_with_backoff_and_does_not_drop_the_track():
    slept = []
    attempts = {"track": 0}

    def handler(request):
        if request.url.host == "accounts.spotify.com":
            return token_response()
        attempts["track"] += 1
        if attempts["track"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=web_track())

    adapter = SpotifyWeb(
        "id",
        "secret",
        http=web_client(handler),
        sleep=slept.append,
        public_fallback=False,
    )

    track = adapter.track("t1")

    assert track.native_id == "t1"
    assert attempts["track"] == 2
    assert slept and slept[0] > 0


def test_artist_discography_without_credentials_names_the_environment():
    adapter = EmbedSpotify(
        http=embed_client(
            {
                "/embed/artist/ar": {
                    "id": "ar",
                    "name": "The Artist",
                    "trackList": [],
                }
            }
        ),
        sleep=lambda _seconds: None,
    )

    with pytest.raises(SpotifyCredentialsError) as error:
        adapter.artist_albums("ar")

    assert "SPOTIFY_CLIENT_ID" in str(error.value)
    assert "SPOTIFY_CLIENT_SECRET" in str(error.value)


def test_spotify_package_exposes_no_audio_methods():
    adapter = EmbedSpotify(http=embed_client({}))
    assert not hasattr(adapter, "stream")
    assert not hasattr(adapter, "qualities")


def test_embed_playlist_and_album_skip_episodes_and_local_files():
    entity = {
        "id": "p1",
        "name": "Mix",
        "trackList": [
            {
                "uri": "spotify:track:t1",
                "title": "Song",
                "subtitle": "Artist",
                "duration": 100000,
            },
            {
                "uri": "spotify:episode:ep1",
                "title": "Podcast Episode",
                "subtitle": "Show",
                "duration": 300000,
            },
            {
                "uri": "spotify:local:Artist:Album:Title:123",
                "title": "Local File",
                "subtitle": "Artist",
                "duration": 120000,
            },
            {
                "id": "ep2",
                "uri": "spotify:episode:ep2",
                "title": "Episode with id",
                "subtitle": "Show",
            },
            {"id": "loc2", "isLocal": True, "title": "Flagged local", "subtitle": "Artist"},
            {"id": "ep3", "type": "episode", "title": "Typed episode", "subtitle": "Show"},
        ],
    }
    adapter = EmbedSpotify(
        http=embed_client({"/embed/playlist/p1": entity}),
        sleep=lambda _seconds: None,
    )

    tracks = adapter.playlist_tracks("p1")

    assert [(track.id, track.title) for track in tracks] == [("t1", "Song")]

    album_entity = {
        "id": "a1",
        "name": "Album",
        "artists": [{"name": "Artist"}],
        "trackList": entity["trackList"],
    }
    album_adapter = EmbedSpotify(
        http=embed_client({"/embed/album/a1": album_entity}),
        sleep=lambda _seconds: None,
    )
    assert [t.id for t in album_adapter.album_tracks("a1")] == ["t1"]


def test_mapping_native_id_rejects_non_track_uri_types():
    from jukebox.spotify._mapping import native_id

    assert native_id({"uri": "spotify:track:t1"}) == "t1"
    assert native_id({"uri": "spotify:album:a1"}) == "a1"
    assert native_id({"uri": "spotify:episode:ep1"}) == ""
    assert native_id({"uri": "spotify:show:s1"}) == ""
    assert native_id({"uri": "spotify:local:Artist:Album:Title:123"}) == ""


def test_web_artist_albums_next_page_fallback_preserves_query_parameters():
    album_requests = []

    def handler(request):
        if request.url.host == "accounts.spotify.com":
            return token_response()
        if request.url.path == "/v1/artists/ar/albums":
            params = parse_qs(request.url.query.decode())
            album_requests.append(params)
            offset = int(params.get("offset", ["0"])[0])
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": f"a{offset + 1}",
                            "name": f"A{offset + 1}",
                            "release_date": f"{2020 + offset}-01-01",
                            "artists": [{"name": "Ar"}],
                            "total_tracks": 1,
                        }
                    ],
                    "total": 2,
                    "next": None,
                },
            )
        return httpx.Response(404)

    adapter = web_adapter(web_client(handler))

    albums = adapter.artist_albums("ar")

    assert [album.id for album in albums] == ["a1", "a2"]
    assert len(album_requests) == 2
    assert all(
        params.get("include_groups") == ["album,single,ep,compilation"]
        for params in album_requests
    )
    assert album_requests[1]["offset"] == ["1"]
    assert album_requests[1]["limit"] == ["50"]
