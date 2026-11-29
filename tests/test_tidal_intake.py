import json
from pathlib import Path

import httpx
import pytest

import qobuz_downloader.tidal.metadata as tidal_metadata
from qobuz_downloader.domain import Album
from qobuz_downloader.intake import collect
from qobuz_downloader.tidal.metadata import TidalMetadata

FIXTURES = Path(__file__).parent / "fixtures" / "tidal"
PARTNER_TOKEN = "TPIsV0A9lyiqKl9u"
PLAYLIST_ID = "3f2d9c1a-1111-2222-3333-444455556666"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


_STATIC = {
    "tracks/233554206": "track.json",
    "albums/501": "album_501.json",
    "albums/502": "album_502.json",
    "albums/503": "album_503.json",
    "artists/7804": "artist.json",
    f"playlists/{PLAYLIST_ID}": "playlist.json",
}

_PAGED = {
    "albums/501/tracks": "album_501_tracks.json",
    "albums/502/tracks": "album_502_tracks.json",
    "albums/503/tracks": "album_503_tracks.json",
    "artists/7804/albums": "artist_albums.json",
    f"playlists/{PLAYLIST_ID}/tracks": "playlist_tracks.json",
}


class FakeTidalAPI:
    """Serves captured partner-API JSON with limit/offset paging."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._static = {path: _load(name) for path, name in _STATIC.items()}
        self._paged = {path: _load(name) for path, name in _PAGED.items()}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/v1/")
        if path in self._static:
            return httpx.Response(200, json=self._static[path])
        if path in self._paged:
            document = self._paged[path]
            items = document.get("items") or []
            offset = int(request.url.params.get("offset", 0))
            limit = int(request.url.params.get("limit", len(items)))
            return httpx.Response(
                200,
                json={
                    "items": items[offset : offset + limit],
                    "totalNumberOfItems": document.get(
                        "totalNumberOfItems", len(items)
                    ),
                },
            )
        return httpx.Response(
            404, json={"status": 404, "userMessage": "not found"}
        )


def _adapter(api: FakeTidalAPI, *, page_size: int = 100) -> TidalMetadata:
    client = httpx.Client(transport=httpx.MockTransport(api))
    return TidalMetadata(http=client, page_size=page_size)


def _assert_partner_requests(api: FakeTidalAPI) -> None:
    assert api.requests
    for request in api.requests:
        assert request.headers.get("X-Tidal-Token") == PARTNER_TOKEN
        assert "Authorization" not in request.headers
        assert "playbackinfopostpaywall" not in request.url.path
        assert request.url.params.get("countryCode") == "US"


def _requests_to(api: FakeTidalAPI, path: str) -> list[httpx.Request]:
    return [
        request
        for request in api.requests
        if request.url.path == f"/v1/{path}"
    ]


def test_track_url_resolves_without_a_login():
    api = FakeTidalAPI()
    adapter = _adapter(api)

    result = collect(
        "https://tidal.com/track/233554206", platforms={"tidal": adapter}
    )

    assert result.failures == []
    assert len(result.items) == 1
    item = result.items[0]
    assert (item.platform, item.kind, item.native_id) == (
        "tidal",
        "track",
        "233554206",
    )
    assert len(item.tracks) == 1
    track = item.tracks[0]
    assert track.platform == "tidal"
    assert track.native_id == "233554206"
    assert track.title == "Night Crawling"
    assert track.artist == "Miley Cyrus"
    assert track.album == "Plastic Hearts"
    assert track.album_artist == "Miley Cyrus"
    assert track.track_number == 4
    assert track.disc_number == 1
    assert track.track_total == 15
    assert track.year == 2020
    assert track.isrc == "USRC12003746"
    assert track.duration_seconds == 189
    assert track.cover_url == (
        "https://resources.tidal.com/images/"
        "aaaaaaaa/bbbb/cccc/dddd/eeeeeeeeeeee/orig.jpg"
    )
    _assert_partner_requests(api)


def test_album_url_pages_tracks_and_carries_multi_disc_numbers():
    api = FakeTidalAPI()
    adapter = _adapter(api, page_size=2)

    result = collect("https://tidal.com/album/501", platforms={"tidal": adapter})

    assert result.failures == []
    item = result.items[0]
    album = item.metadata
    assert isinstance(album, Album)
    assert album.title == "The Wall"
    assert album.artist == "Pink Floyd"
    assert album.album_artist == "Pink Floyd"
    assert album.tracks_count == 4
    assert album.year == 1979
    assert album.release_type == "album"
    assert album.cover_url == (
        "https://resources.tidal.com/images/"
        "11111111/aaaa/bbbb/cccc/222222222222/orig.jpg"
    )

    assert [track.native_id for track in item.tracks] == [
        "1001",
        "1002",
        "1003",
        "1004",
    ]
    assert [track.disc_number for track in item.tracks] == [1, 1, 2, 2]
    assert [track.track_number for track in item.tracks] == [1, 2, 1, 2]
    assert [track.isrc for track in item.tracks] == [
        "GB1AA7900001",
        "GB1AA7900002",
        "GB1AA7900003",
        "GB1AA7900004",
    ]
    for track in item.tracks:
        assert track.album == "The Wall"
        assert track.album_artist == "Pink Floyd"
        assert track.year == 1979
        assert track.track_total == 4
        assert track.collection == "The Wall"
        assert track.cover_url

    track_pages = _requests_to(api, "albums/501/tracks")
    assert [int(page.url.params["offset"]) for page in track_pages] == [0, 2]
    assert [int(page.url.params["limit"]) for page in track_pages] == [2, 2]
    _assert_partner_requests(api)


def test_playlist_keeps_order_duplicates_and_unwraps_items():
    api = FakeTidalAPI()
    adapter = _adapter(api, page_size=2)

    result = collect(
        f"https://tidal.com/playlist/{PLAYLIST_ID}",
        platforms={"tidal": adapter},
    )

    assert result.failures == []
    item = result.items[0]
    assert item.metadata.title == "Road Trip"
    assert item.metadata.track_count == 4
    assert [track.native_id for track in item.tracks] == [
        "4001",
        "4002",
        "4001",
        "4003",
    ]
    assert all(track.collection == "Road Trip" for track in item.tracks)

    first = item.tracks[0]
    assert first.title == "One"
    assert first.artist == "Artist One"
    assert first.album == "Album One"
    assert first.album_artist == "Artist One"
    assert first.track_number == 2
    assert first.disc_number == 1
    assert first.track_total == 10
    assert first.year == 2001
    assert first.isrc == "USAA10100001"
    assert first.cover_url == (
        "https://resources.tidal.com/images/"
        "77777777/aaaa/bbbb/cccc/888888888888/orig.jpg"
    )

    # The second entry carries only ``albumTitle``; unavailable album fields
    # stay None instead of becoming empty strings.
    second = item.tracks[1]
    assert second.album == "Album Two"
    assert second.album_artist is None
    assert second.year is None
    assert second.track_total is None

    pages = _requests_to(api, f"playlists/{PLAYLIST_ID}/tracks")
    assert [int(page.url.params["offset"]) for page in pages] == [0, 2]
    _assert_partner_requests(api)


def test_artist_url_pages_albums_then_resolves_each_album():
    api = FakeTidalAPI()
    adapter = _adapter(api, page_size=2)

    result = collect("https://tidal.com/artist/7804", platforms={"tidal": adapter})

    assert result.failures == []
    item = result.items[0]
    assert item.metadata.name == "Pink Floyd"
    assert [group.album.title for group in item.albums] == [
        "The Wall",
        "Animals",
        "Meddle",
    ]
    assert [len(group.tracks) for group in item.albums] == [4, 3, 2]
    assert [track.native_id for track in item.tracks] == [
        "1001",
        "1002",
        "1003",
        "1004",
        "2001",
        "2002",
        "2003",
        "3001",
        "3002",
    ]
    assert [track.album for track in item.tracks] == [
        "The Wall",
        "The Wall",
        "The Wall",
        "The Wall",
        "Animals",
        "Animals",
        "Animals",
        "Meddle",
        "Meddle",
    ]
    assert [track.disc_number for track in item.tracks] == [
        1,
        1,
        2,
        2,
        1,
        1,
        1,
        1,
        1,
    ]

    album_pages = _requests_to(api, "artists/7804/albums")
    assert [int(page.url.params["offset"]) for page in album_pages] == [0, 2]
    # Each album is fetched once from the artist listing, then its tracks are
    # paged without a second album request.
    assert len(_requests_to(api, "albums/501")) == 0
    _assert_partner_requests(api)


def test_track_falls_back_to_album_title_when_album_is_absent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 7,
                "title": "Loose Cut",
                "duration": 120,
                "artists": [{"name": "Somebody"}],
                "albumTitle": "Loose Album",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        track = TidalMetadata(http=client).track("7")

    assert track.album == "Loose Album"
    assert track.album_artist is None
    assert track.year is None


@pytest.mark.parametrize(
    "url,native_id",
    [
        ("https://tidal.com/track/999", "999"),
        ("https://tidal.com/album/999", "999"),
        ("https://tidal.com/artist/999", "999"),
        ("https://tidal.com/playlist/999", "999"),
    ],
)
def test_a_404_is_a_metadata_error_naming_the_tidal_id(url, native_id):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"status": 404, "userMessage": "not found"}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        adapter = TidalMetadata(http=client)
        result = collect(url, platforms={"tidal": adapter})

    assert result.items == []
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.reason == "metadata error"
    assert failure.platform == "tidal"
    assert failure.native_id == native_id
    assert native_id in (failure.detail or "")


def test_metadata_adapter_has_no_login_or_playback_code():
    source = Path(tidal_metadata.__file__).read_text(encoding="utf-8")
    for forbidden in (
        "ensure_login",
        "has_login",
        "playbackinfopostpaywall",
        "_load_cache",
        "_access_token",
        "Authorization",
        "qobuz_downloader.tidal.live",
    ):
        assert forbidden not in source
