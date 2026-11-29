import ast
from pathlib import Path

import httpx
import pytest

import qobuz_downloader.qobuz._metadata as metadata_module
from qobuz_downloader.intake import collect
from qobuz_downloader.qobuz import QobuzMetadata

APP_ID = "712109809"
TOKEN = "anon-token"
COVER = "https://static.qobuz.com/images/covers/22/62/0060254746222_600.jpg"


def album_payload(
    album_id: str,
    title: str,
    *,
    artist: str = "Album Artist",
    year: str = "2006-10-27",
    tracks: list[dict] | None = None,
    tracks_count: int | None = None,
    media_count: int = 1,
) -> dict:
    items = tracks or []
    return {
        "id": album_id,
        "title": title,
        "artist": {"id": 1, "name": artist},
        "artists": [{"id": 1, "name": artist, "roles": ["main-artist"]}],
        "tracks_count": tracks_count if tracks_count is not None else len(items),
        "media_count": media_count,
        "release_date_original": year,
        "released_at": 1161900000,
        "release_type": "album",
        "image": {"large": COVER, "small": COVER, "thumbnail": COVER},
        "tracks": {"items": items},
    }


def track_payload(
    track_id: int,
    title: str,
    *,
    disc: int = 1,
    number: int = 1,
    isrc: str = "GBUM70603730",
    duration: int = 214,
    album: dict | None = None,
    performer: str = "Track Artist",
) -> dict:
    return {
        "id": track_id,
        "title": title,
        "track_number": number,
        "media_number": disc,
        "isrc": isrc,
        "duration": duration,
        "release_date_original": "2006-10-27",
        "performer": {"name": performer},
        "album": album,
    }


ALBUM = album_payload(
    "0060254746222",
    "Back To Black",
    artist="Amy Winehouse",
    tracks_count=3,
    media_count=2,
    tracks=[
        track_payload(
            101, "Rehab", disc=1, number=1, performer="Amy Winehouse"
        ),
        track_payload(
            102, "You Know I'm No Good", disc=1, number=2,
            performer="Amy Winehouse",
        ),
        track_payload(
            103, "Back To Black", disc=2, number=1,
            isrc="GBUM70603732", performer="Amy Winehouse",
        ),
    ],
)

ARTIST_ALBUMS = [
    album_payload(
        "album-one",
        "First Album",
        artist="The Artist",
        tracks=[
            track_payload(201, "One", number=1, performer="The Artist"),
            track_payload(202, "Two", number=2, performer="The Artist"),
        ],
    ),
    album_payload(
        "album-two",
        "Second Album",
        artist="The Artist",
        tracks=[track_payload(203, "Three", number=1, performer="The Artist")],
    ),
    album_payload(
        "album-three",
        "Third Album",
        artist="The Artist",
        tracks=[track_payload(204, "Four", number=1, performer="The Artist")],
    ),
]

PLAYLIST_TRACKS = [
    track_payload(101, "Rehab", number=1, album=ALBUM),
    track_payload(102, "You Know I'm No Good", number=2, album=ALBUM),
    track_payload(101, "Rehab", number=1, album=ALBUM),
]


class Routes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.headers: list[dict[str, str]] = []
        self.bundle = (
            f'qobuzapi={{app_id:"{APP_ID}",app_secret:'
            f'"589be88e4538daea11f509d29e4a23b1",base_method:'
            f'"/api.json/0.2/"}},'
            f'user_auth_token:"{TOKEN}"'
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path, dict(request.url.params)))
        self.headers.append(dict(request.headers))
        path = request.url.path

        if path == "/":
            return httpx.Response(
                200,
                text=(
                    '<script type="text/javascript" '
                    'src="/resources/2.2.3/js/main.js"></script>'
                ),
            )
        if path.endswith("/js/main.js"):
            return httpx.Response(200, text=self.bundle)
        if path.endswith("track/get"):
            track_id = request.url.params.get("track_id")
            if track_id == "101":
                return httpx.Response(200, json=ALBUM["tracks"]["items"][0] | {
                    "album": ALBUM,
                })
            if track_id == "404":
                return httpx.Response(
                    404,
                    json={"code": 404, "message": "No result matching given argument"},
                )
            return httpx.Response(200, json=ALBUM["tracks"]["items"][1] | {
                "album": ALBUM,
            })
        if path.endswith("album/get"):
            album_id = request.url.params.get("album_id")
            if album_id == ALBUM["id"]:
                return httpx.Response(200, json=ALBUM)
            for payload in ARTIST_ALBUMS:
                if payload["id"] == album_id:
                    return httpx.Response(200, json=payload)
            return httpx.Response(404, json={"code": 404})
        if path.endswith("artist/get"):
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "name": "The Artist",
                    "albums_count": len(ARTIST_ALBUMS),
                    "albums": {
                        "total": len(ARTIST_ALBUMS),
                        "offset": 0,
                        "limit": 500,
                        "items": ARTIST_ALBUMS,
                    },
                },
            )
        if path.endswith("playlist/get"):
            offset = int(request.url.params.get("offset") or 0)
            limit = int(request.url.params.get("limit") or 500)
            batch = PLAYLIST_TRACKS[offset : offset + limit]
            return httpx.Response(
                200,
                json={
                    "id": 77,
                    "name": "Classic Rock Roadtrip",
                    "tracks_count": len(PLAYLIST_TRACKS),
                    "image": {"large": COVER},
                    "tracks": {
                        "offset": offset,
                        "limit": limit,
                        "total": len(PLAYLIST_TRACKS),
                        "items": batch,
                    },
                },
            )
        return httpx.Response(404, json={})


def adapter(routes: Routes, **kwargs) -> QobuzMetadata:
    client = httpx.Client(transport=httpx.MockTransport(routes))
    values = {"client": client, "sleep": lambda _: None}
    values.update(kwargs)
    return QobuzMetadata(**values)


def test_discovered_app_id_and_token_are_used(monkeypatch):
    monkeypatch.setenv("QOBUZ_EMAIL", "must-not-be-read@example.com")
    monkeypatch.setenv("QOBUZ_USER_AUTH_TOKEN", "must-not-be-read")
    routes = Routes()
    qobuz = adapter(routes)

    result = collect(
        "https://open.qobuz.com/track/101", platforms={"qobuz": qobuz}
    )

    assert result.failures == []
    assert routes.calls[0][0] == "/"
    assert any(path.endswith("main.js") for path, _ in routes.calls)
    track_request = next(
        params
        for path, params in routes.calls
        if path.endswith("track/get")
    )
    assert track_request["app_id"] == APP_ID
    assert any(
        headers.get("x-user-auth-token") == TOKEN
        for headers in routes.headers
    )


def test_track_url_carries_matching_metadata():
    qobuz = adapter(Routes())

    result = collect(
        "https://open.qobuz.com/track/101", platforms={"qobuz": qobuz}
    )

    assert result.failures == []
    track = result.tracks[0]
    assert track.title == "Rehab"
    assert track.artist == "Amy Winehouse"
    assert track.album == "Back To Black"
    assert track.album_artist == "Amy Winehouse"
    assert track.year == 2006
    assert track.disc_number == 1
    assert track.track_number == 1
    assert track.track_total == 3
    assert track.isrc == "GBUM70603730"
    assert track.cover_url == COVER
    assert track.duration_seconds == 214
    assert track.platform == "qobuz"
    assert track.native_id == "101"


def test_album_url_returns_every_track_with_disc_numbers():
    qobuz = adapter(Routes())

    result = collect(
        "https://www.qobuz.com/gb-en/album/back-to-black/"
        "0060254746222",
        platforms={"qobuz": qobuz},
    )

    assert result.failures == []
    assert result.items[0].metadata.title == "Back To Black"
    assert [track.native_id for track in result.tracks] == ["101", "102", "103"]
    assert [track.disc_number for track in result.tracks] == [1, 1, 2]
    assert [track.track_number for track in result.tracks] == [1, 2, 1]
    assert [track.track_total for track in result.tracks] == [3, 3, 3]
    assert all(track.album_artist == "Amy Winehouse" for track in result.tracks)
    assert all(track.year == 2006 for track in result.tracks)


def test_playlist_url_pages_and_preserves_order_and_duplicates():
    routes = Routes()
    qobuz = adapter(routes, page_size=2)

    result = collect(
        "https://play.qobuz.com/playlist/77", platforms={"qobuz": qobuz}
    )

    assert result.failures == []
    playlist = result.items[0].metadata
    assert playlist.title == "Classic Rock Roadtrip"
    assert playlist.track_count == 3
    assert [track.native_id for track in result.tracks] == ["101", "102", "101"]
    assert [track.track_number for track in result.tracks] == [1, 2, 3]
    assert all(track.collection == "Classic Rock Roadtrip" for track in result.tracks)
    playlist_requests = [
        params for path, params in routes.calls if path.endswith("playlist/get")
    ]
    assert [int(params["offset"]) for params in playlist_requests] == [0, 2]


def test_artist_url_expands_every_album_and_its_tracks():
    qobuz = adapter(Routes())

    result = collect(
        "https://open.qobuz.com/artist/7", platforms={"qobuz": qobuz}
    )

    assert result.failures == []
    item = result.items[0]
    assert item.metadata.name == "The Artist"
    assert [group.album.title for group in item.albums] == [
        "First Album",
        "Second Album",
        "Third Album",
    ]
    assert [track.native_id for track in item.tracks] == [
        "201",
        "202",
        "203",
        "204",
    ]
    assert all(track.album for track in item.tracks)
    assert all(track.track_total for track in item.tracks)


def test_expired_token_is_refreshed_once_then_retried():
    seen_tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("track/get"):
            token = request.headers.get("X-User-Auth-Token")
            seen_tokens.append(token)
            if token == "stale":
                return httpx.Response(401, json={"code": 401})
            return httpx.Response(200, json=ALBUM["tracks"]["items"][0] | {
                "album": ALBUM,
            })
        return httpx.Response(404, json={})

    qobuz = QobuzMetadata(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        app_id=APP_ID,
        token="stale",
        token_provider=lambda: "fresh",
        sleep=lambda _: None,
    )

    result = collect(
        "https://open.qobuz.com/track/101", platforms={"qobuz": qobuz}
    )

    assert result.failures == []
    assert seen_tokens == ["stale", "fresh"]


def test_expired_token_falls_back_to_app_id_only():
    seen_tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("track/get"):
            token = request.headers.get("X-User-Auth-Token")
            seen_tokens.append(token)
            if token:
                return httpx.Response(401, json={"code": 401})
            return httpx.Response(200, json=ALBUM["tracks"]["items"][0] | {
                "album": ALBUM,
            })
        return httpx.Response(404, json={})

    qobuz = QobuzMetadata(
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        app_id=APP_ID,
        token="stale",
        token_provider=lambda: None,
        sleep=lambda _: None,
    )

    result = collect(
        "https://open.qobuz.com/track/101", platforms={"qobuz": qobuz}
    )

    assert result.failures == []
    assert seen_tokens == ["stale", None]


def test_definitive_404_is_a_metadata_error_not_a_credential_error():
    qobuz = adapter(
        Routes(),
        app_id=APP_ID,
        token=TOKEN,
    )

    result = collect(
        "https://open.qobuz.com/track/404", platforms={"qobuz": qobuz}
    )

    assert result.tracks == []
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.reason == "metadata error"
    assert failure.native_id == "404"
    assert "HTTP 404" in (failure.detail or "")
    assert "Qobuz metadata unavailable" in (failure.detail or "")
    assert "credential" not in (failure.detail or "").lower()
    assert "login" not in (failure.detail or "").lower()


def test_metadata_module_never_imports_streaming_or_reads_environment():
    source = Path(metadata_module.__file__).read_text()
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)

    assert "qobuz_downloader.qobuz.live" not in imported
    assert "stream" not in imported
    assert "qualities" not in imported
    assert "QOBUZ_" not in source
    assert "has_login" not in source
    assert "ensure_login" not in source
    assert "credential.parameters" not in source
