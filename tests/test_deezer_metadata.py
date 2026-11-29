"""Offline tests for the metadata-only Deezer intake adapter.

Every payload here is a captured-shape ``api.deezer.com`` document loaded
from ``tests/fixtures/deezer``.  No test reads ``DEEZER_ARL``, performs a
login, contacts gw-light, or touches decryption.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import httpx
import pytest

import qobuz_downloader.deezer._metadata as metadata_module
from qobuz_downloader.deezer._metadata import DeezerMetadata, DeezerMetadataError
from qobuz_downloader.domain import Album, Artist, Playlist, Track
from qobuz_downloader.intake import collect

FIXTURES = Path(__file__).parent / "fixtures" / "deezer"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_arl(monkeypatch):
    monkeypatch.delenv("DEEZER_ARL", raising=False)


class PublicApi:
    """A mocked api.deezer.com serving fixture payloads by path and index."""

    def __init__(self, routes: dict[tuple[str, int], dict]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, int]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.lstrip("/")
        index = int(request.url.params.get("index", "0"))
        self.calls.append((path, index))
        payload = self.routes.get((path, index))
        if payload is None:
            return httpx.Response(
                404,
                json={
                    "error": {
                        "type": "DataException",
                        "message": "no data",
                        "code": 800,
                    }
                },
            )
        return httpx.Response(200, json=payload)


def resolve(url: str, routes: dict[tuple[str, int], dict]):
    handler = PublicApi(routes)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = collect(
            url, platforms={"deezer": DeezerMetadata(http=client)}
        )
    return result, handler


def test_track_url_resolves_without_arl():
    result, handler = resolve(
        "https://www.deezer.com/en/track/3135556",
        {("track/3135556", 0): fixture("track.json")},
    )

    assert result.failures == []
    item = result.items[0]
    assert (item.platform, item.kind, item.native_id) == (
        "deezer",
        "track",
        "3135556",
    )
    assert isinstance(item.metadata, Track)
    track = item.metadata
    assert track.title == "Harder, Better, Faster, Stronger"
    assert track.artist == "Daft Punk"
    assert track.album == "Discovery"
    assert track.duration_seconds == 224
    assert track.isrc == "GBDUW0000059"
    assert track.track_number == 2
    assert track.disc_number == 1
    assert track.track_total == 14
    assert track.year == 2001
    assert track.collection == "Discovery"
    assert track.cover_url.endswith("/1000x1000-000000-80-0-0.jpg")
    assert (track.platform, track.native_id) == ("deezer", "3135556")
    assert item.tracks == [track]
    assert handler.calls == [("track/3135556", 0)]


def test_album_with_more_than_25_tracks_is_fully_collected():
    result, handler = resolve(
        "https://deezer.com/album/900001",
        {
            ("album/900001", 0): fixture("album.json"),
            ("album/900001/tracks", 25): fixture("album_tracks_page_2.json"),
        },
    )

    assert result.failures == []
    item = result.items[0]
    assert item.kind == "album"
    assert isinstance(item.metadata, Album)
    album = item.metadata
    assert album.title == "Long Player"
    assert album.artist == "The Testers"
    assert album.album_artist == "The Testers"
    assert album.tracks_count == 27
    assert album.year == 2019
    assert album.release_type == "album"
    assert album.cover_url.endswith("/1000x1000-000000-80-0-0.jpg")
    assert (album.platform, album.native_id) == ("deezer", "900001")

    assert len(item.tracks) == 27
    assert [track.track_number for track in item.tracks] == list(
        range(1, 16)
    ) + list(range(1, 13))
    assert [track.disc_number for track in item.tracks] == [1] * 15 + [2] * 12
    assert all(track.track_total == 27 for track in item.tracks)
    assert all(track.album == "Long Player" for track in item.tracks)
    assert all(track.album_artist == "The Testers" for track in item.tracks)
    assert all(track.year == 2019 for track in item.tracks)
    assert all(track.collection == "Long Player" for track in item.tracks)
    assert all(track.isrc for track in item.tracks)
    assert len({track.isrc for track in item.tracks}) == 27
    assert all(track.cover_url for track in item.tracks)
    assert handler.calls == [
        ("album/900001", 0),
        ("album/900001/tracks", 25),
    ]


def test_playlist_preserves_order_duplicates_and_pages_the_edge():
    result, handler = resolve(
        "https://www.deezer.com/en/playlist/700001",
        {
            ("playlist/700001", 0): fixture("playlist.json"),
            ("playlist/700001/tracks", 4): fixture(
                "playlist_tracks_page_2.json"
            ),
        },
    )

    assert result.failures == []
    item = result.items[0]
    assert item.kind == "playlist"
    assert isinstance(item.metadata, Playlist)
    playlist = item.metadata
    assert playlist.title == "Road Trip"
    assert playlist.track_count == 5
    assert playlist.url == "https://www.deezer.com/playlist/700001"

    assert [track.title for track in item.tracks] == [
        "One",
        "Two",
        "One",
        "Three",
        "Four",
    ]
    assert [track.native_id for track in item.tracks] == [
        "101",
        "102",
        "101",
        "103",
        "104",
    ]
    assert all(track.collection == "Road Trip" for track in item.tracks)
    assert [track.album for track in item.tracks] == [
        "Second Record",
        "Second Record",
        "Second Record",
        "Third EP",
        "Third EP",
    ]
    assert all(track.year for track in item.tracks)
    assert all(track.cover_url for track in item.tracks)

    # No album request was made per playlist entry: the nested partial
    # album supplied the title, year and cover.
    assert handler.calls == [
        ("playlist/700001", 0),
        ("playlist/700001/tracks", 4),
    ]


def test_artist_returns_all_albums_across_pages_and_each_albums_tracks():
    result, handler = resolve(
        "https://www.deezer.com/artist/800001",
        {
            ("artist/800001", 0): fixture("artist.json"),
            ("artist/800001/albums", 0): fixture("artist_albums_page_1.json"),
            ("artist/800001/albums", 2): fixture("artist_albums_page_2.json"),
            ("album/900001", 0): fixture("album.json"),
            ("album/900001/tracks", 25): fixture(
                "album_tracks_page_2.json"
            ),
            ("album/900002", 0): fixture("album_900002.json"),
            ("album/900003", 0): fixture("album_900003.json"),
        },
    )

    assert result.failures == []
    item = result.items[0]
    assert item.kind == "artist"
    assert isinstance(item.metadata, Artist)
    assert item.metadata.name == "The Testers"
    assert [group.album.title for group in item.albums] == [
        "Long Player",
        "Second Record",
        "Third EP",
    ]
    assert [len(group.tracks) for group in item.albums] == [27, 2, 1]
    assert len(item.tracks) == 30

    for group in item.albums:
        for track in group.tracks:
            assert track.album == group.album.title
            assert track.album_artist == "The Testers"
            assert track.track_total == group.album.tracks_count
            assert track.year == group.album.year
            assert track.collection == group.album.title

    assert [track.track_number for track in item.albums[1].tracks] == [1, 2]
    assert [track.disc_number for track in item.albums[1].tracks] == [1, 1]
    assert ("artist/800001/albums", 2) in handler.calls
    assert ("album/900001/tracks", 25) in handler.calls


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            httpx.Response(
                404,
                json={
                    "error": {
                        "type": "DataException",
                        "message": "no data",
                        "code": 800,
                    }
                },
            ),
            "HTTP 404",
        ),
        (
            httpx.Response(
                200,
                json={
                    "error": {
                        "type": "DataException",
                        "message": "no data",
                        "code": 800,
                    }
                },
            ),
            "no data",
        ),
    ],
)
def test_missing_or_private_playlist_is_a_metadata_error_with_the_id(
    response, expected
):
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = collect(
            "https://www.deezer.com/playlist/999999",
            platforms={"deezer": DeezerMetadata(http=client)},
        )

    assert result.items == []
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.reason == "metadata error"
    assert failure.platform == "deezer"
    assert failure.kind == "playlist"
    assert failure.native_id == "999999"
    assert "999999" in (failure.detail or "")
    assert expected in (failure.detail or "")


def test_parse_url_covers_all_four_kinds():
    adapter = DeezerMetadata(
        http=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(404))
        )
    )
    assert adapter.parse_url("https://www.deezer.com/en/track/1") == (
        "track",
        "1",
    )
    assert adapter.parse_url("https://deezer.com/album/2") == ("album", "2")
    assert adapter.parse_url("https://www.deezer.com/artist/3") == (
        "artist",
        "3",
    )
    assert adapter.parse_url("https://www.deezer.com/playlist/4") == (
        "playlist",
        "4",
    )
    with pytest.raises(ValueError, match="not a deezer URL"):
        adapter.parse_url("https://open.spotify.com/track/1")


def test_adapter_exposes_no_streaming_or_login_surface():
    adapter = DeezerMetadata(
        http=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(404))
        )
    )
    for name in ("stream", "qualities", "has_login", "ensure_login"):
        assert not hasattr(adapter, name)


def test_metadata_modules_import_no_streaming_or_credentials():
    package = Path(metadata_module.__file__).parent
    forbidden_names = {
        "DEEZER_ARL",
        "has_login",
        "ensure_login",
        "stream",
        "qualities",
        "_song_data",
        "Blowfish",
        "DecryptingSource",
    }
    forbidden_modules = {
        "Crypto",
        "Crypto.Cipher",
        "Crypto.Cipher.Blowfish",
        "qobuz_downloader.deezer.live",
        "qobuz_downloader.engine",
        "qobuz_downloader.source",
    }

    for name in ("_metadata.py", "_pagination.py"):
        path = package / name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in forbidden_modules, path
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "") not in forbidden_modules, path
                for alias in node.names:
                    assert alias.name not in forbidden_names, path
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names, path
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_names, path
