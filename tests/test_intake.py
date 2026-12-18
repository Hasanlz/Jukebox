import ast
from pathlib import Path

import httpx
import pytest

import jukebox.intake as intake
from jukebox.domain import Album, Artist, Playlist, Track
from jukebox.intake import FakePlatform, collect
from jukebox.queue import SqliteQueue
from jukebox.queue._model import WantedOccurrence, grouping_key
from jukebox.text import (
    clean_album,
    clean_album_tag,
    clean_title,
    duration_score,
    normalize,
    similarity,
)


def make_track(native_id: str, **overrides) -> Track:
    values = dict(
        id=native_id,
        title=f"Title {native_id}",
        artist="Track Artist",
        album="Album",
        track_number=1,
        duration_seconds=180,
        album_artist="Album Artist",
        year=2020,
        disc_number=1,
        cover_url=f"https://covers.example/{native_id}.jpg",
    )
    values.update(overrides)
    return Track(**values)


def make_album(native_id: str, **overrides) -> Album:
    values = dict(
        id=native_id,
        title=f"Album {native_id}",
        artist="Album Artist",
        tracks_count=2,
        year=2020,
        cover_url=f"https://covers.example/album-{native_id}.jpg",
        native_id=native_id,
    )
    values.update(overrides)
    return Album(**values)


def make_artist(native_id: str, **overrides) -> Artist:
    values = dict(id=native_id, name="Artist", native_id=native_id)
    values.update(overrides)
    return Artist(**values)


def make_playlist(native_id: str, **overrides) -> Playlist:
    values = dict(id=native_id, title="Mix", native_id=native_id)
    values.update(overrides)
    return Playlist(**values)


def full_platform(name: str) -> FakePlatform:
    return FakePlatform(
        name,
        tracks={"1": make_track("1")},
        albums={"2": make_album("2")},
        album_tracks={"2": [make_track("11"), make_track("12")]},
        artists={"3": make_artist("3")},
        artist_albums={"3": [make_album("2")]},
        artist_tracks={"3": [make_track("11"), make_track("12")]},
        playlists={"4": make_playlist("4")},
        playlist_tracks={"4": [make_track("11"), make_track("12")]},
    )


PLATFORM_URLS = {
    "spotify": {
        "track": "https://open.spotify.com/track/1",
        "album": "https://open.spotify.com/album/2",
        "artist": "https://open.spotify.com/artist/3",
        "playlist": "https://open.spotify.com/playlist/4",
    },
    "qobuz": {
        "track": "https://open.qobuz.com/track/1",
        "album": "https://open.qobuz.com/album/2",
        "artist": "https://open.qobuz.com/artist/3",
        "playlist": "https://open.qobuz.com/playlist/4",
    },
    "deezer": {
        "track": "https://www.deezer.com/en/track/1",
        "album": "https://www.deezer.com/en/album/2",
        "artist": "https://www.deezer.com/en/artist/3",
        "playlist": "https://www.deezer.com/en/playlist/4",
    },
    "tidal": {
        "track": "https://tidal.com/browse/track/1",
        "album": "https://listen.tidal.com/album/2",
        "artist": "https://tidal.com/artist/3",
        "playlist": "https://tidal.com/browse/playlist/4",
    },
}

EXPECTED_CALLS = {
    "track": [("track", "1")],
    "album": [("album", "2"), ("album_tracks", "2")],
    "artist": [("artist", "3"), ("artist_albums", "3"), ("album_tracks", "2")],
    "playlist": [("playlist", "4"), ("playlist_tracks", "4")],
}


@pytest.mark.parametrize("platform", sorted(PLATFORM_URLS))
@pytest.mark.parametrize("kind", ["track", "album", "artist", "playlist"])
def test_each_platform_kind_calls_the_right_adapter_methods(platform, kind):
    adapter = full_platform(platform)
    result = collect(
        PLATFORM_URLS[platform][kind], platforms={platform: adapter}
    )

    assert result.failures == []
    assert len(result.items) == 1
    item = result.items[0]
    assert (item.platform, item.kind) == (platform, kind)
    assert adapter.calls == EXPECTED_CALLS[kind]
    assert item.tracks


def test_one_collect_call_accepts_all_sixteen_platform_kind_urls():
    adapters = {name: full_platform(name) for name in PLATFORM_URLS}
    urls = [
        url
        for platform in PLATFORM_URLS.values()
        for url in platform.values()
    ]

    result = collect(urls, platforms=adapters)

    assert result.failures == []
    assert len(result.items) == 16
    assert [item.kind for item in result.items] == [
        "track",
        "album",
        "artist",
        "playlist",
    ] * 4


def test_collect_accepts_a_mixed_list_in_url_order():
    adapters = {name: full_platform(name) for name in PLATFORM_URLS}
    urls = [
        PLATFORM_URLS["spotify"]["track"],
        PLATFORM_URLS["qobuz"]["album"],
        PLATFORM_URLS["deezer"]["artist"],
        PLATFORM_URLS["tidal"]["playlist"],
    ]

    result = collect(urls, platforms=adapters)

    assert result.failures == []
    assert [(item.platform, item.kind) for item in result.items] == [
        ("spotify", "track"),
        ("qobuz", "album"),
        ("deezer", "artist"),
        ("tidal", "playlist"),
    ]
    assert len(result.tracks) == 1 + 2 + 2 + 2


def test_artist_expands_albums_in_platform_order_and_tolerates_one_failure():
    albums = [
        make_album("a1", title="First"),
        make_album("a2", title="Second"),
        make_album("a3", title="Third"),
    ]
    adapter = FakePlatform(
        "qobuz",
        artists={"ar": make_artist("ar")},
        artist_albums={"ar": albums},
        album_tracks={
            "a1": [
                make_track(
                    "t1",
                    album=None,
                    album_artist=None,
                    disc_number=None,
                    track_number=1,
                )
            ],
            "a3": [
                make_track(
                    "t3",
                    album=None,
                    album_artist=None,
                    disc_number=None,
                    track_number=1,
                )
            ],
        },
        errors={("album_tracks", "a2"): RuntimeError("album unavailable")},
    )

    result = collect(
        "https://open.qobuz.com/artist/ar", platforms={"qobuz": adapter}
    )

    assert len(result.items) == 1
    item = result.items[0]
    assert [group.album.title for group in item.albums] == ["First", "Third"]
    assert [track.native_id for track in item.tracks] == ["t1", "t3"]
    assert all(track.album for track in item.tracks)
    assert all(track.album_artist for track in item.tracks)
    assert all(track.disc_number == 1 for track in item.tracks)
    assert all(track.track_number is not None for track in item.tracks)

    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.reason == "metadata error"
    assert failure.native_id == "a2"
    assert "album unavailable" in (failure.detail or "")


def test_playlist_preserves_order_and_duplicates_and_album_metadata():
    first = make_track(
        "t1",
        title="One",
        album="Album One",
        album_artist="Artist One",
        disc_number=1,
        track_number=2,
    )
    second = make_track(
        "t2",
        title="Two",
        album=None,
        album_artist=None,
        disc_number=None,
        track_number=None,
    )
    adapter = FakePlatform(
        "deezer",
        playlists={"4": make_playlist("4", title="My Mix")},
        playlist_tracks={"4": [first, second, first]},
    )

    result = collect(
        "https://www.deezer.com/en/playlist/4", platforms={"deezer": adapter}
    )

    assert result.failures == []
    item = result.items[0]
    assert [track.title for track in item.tracks] == ["One", "Two", "One"]
    assert [track.native_id for track in item.tracks] == ["t1", "t2", "t1"]
    assert all(track.collection == "My Mix" for track in item.tracks)

    assert item.tracks[0].album == "Album One"
    assert item.tracks[0].album_artist == "Artist One"
    assert item.tracks[0].disc_number == 1
    assert item.tracks[0].track_number == 2

    # A missing album is None, never an empty-string sentinel.
    assert item.tracks[1].album is None
    assert item.tracks[1].album_artist is None
    assert item.tracks[1].disc_number is None
    assert item.tracks[1].track_number is None


def test_album_tracks_carry_album_artist_disc_and_track_number():
    album = make_album(
        "a1", title="The Album", artist="The Artist", year=2021, tracks_count=2
    )
    adapter = FakePlatform(
        "spotify",
        albums={"a1": album},
        album_tracks={
            "a1": [
                make_track(
                    "t1",
                    album=None,
                    album_artist=None,
                    disc_number=None,
                    track_number=1,
                    year=None,
                ),
                make_track(
                    "t2",
                    album=None,
                    album_artist=None,
                    disc_number=None,
                    track_number=2,
                    year=None,
                ),
            ]
        },
    )

    result = collect(
        "https://open.spotify.com/album/a1", platforms={"spotify": adapter}
    )

    item = result.items[0]
    assert [track.track_number for track in item.tracks] == [1, 2]
    for track in item.tracks:
        assert track.album == "The Album"
        assert track.album_artist == "The Artist"
        assert track.disc_number == 1
        assert track.year == 2021
        assert track.track_total == 2
        assert track.collection == "The Album"


def test_a_failing_url_records_metadata_error_and_the_rest_still_resolve():
    good = FakePlatform("spotify", tracks={"1": make_track("1")})
    bad = FakePlatform(
        "deezer",
        errors={("track", "9"): RuntimeError("deezer exploded")},
    )

    result = collect(
        [
            "https://www.deezer.com/en/track/9",
            "https://open.spotify.com/track/1",
        ],
        platforms={"spotify": good, "deezer": bad},
    )

    assert [item.native_id for item in result.items] == ["1"]
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.reason == "metadata error"
    assert failure.platform == "deezer"
    assert failure.kind == "track"
    assert failure.native_id == "9"
    assert "deezer exploded" in (failure.detail or "")


def test_unknown_urls_and_missing_adapters_are_explicit_failures():
    adapter = FakePlatform("spotify", tracks={"1": make_track("1")})

    unknown = collect(
        [
            "https://example.com/track/1",
            "https://open.spotify.com/track/1",
        ],
        platforms={"spotify": adapter},
    )
    assert [item.native_id for item in unknown.items] == ["1"]
    assert len(unknown.failures) == 1
    assert unknown.failures[0].reason == "metadata error"

    missing = collect("https://open.spotify.com/track/1", platforms={})
    assert missing.items == []
    assert len(missing.failures) == 1
    assert missing.failures[0].reason == "metadata error"
    assert "no spotify metadata adapter" in (missing.failures[0].detail or "")


def test_collect_resolves_a_short_link_before_dispatching():
    canonical = "https://open.spotify.com/track/1"
    short = "https://spoti.fi/abc"

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == short
        return httpx.Response(302, headers={"location": canonical})

    adapter = FakePlatform("spotify", tracks={"1": make_track("1")})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = collect(
            short, platforms={"spotify": adapter}, client=client
        )

    assert result.failures == []
    assert result.items[0].native_id == "1"
    assert result.items[0].url == short


def test_single_adapter_can_be_passed_instead_of_a_mapping():
    adapter = FakePlatform("spotify", tracks={"1": make_track("1")})
    result = collect("https://open.spotify.com/track/1", platforms=adapter)
    assert result.failures == []
    assert result.items[0].platform == "spotify"


def test_global_registry_supplies_adapters_when_platforms_is_omitted():
    adapter = FakePlatform("spotify", tracks={"1": make_track("1")})
    intake.register(adapter)
    try:
        result = collect("https://open.spotify.com/track/1")
    finally:
        intake.unregister("spotify")

    assert result.failures == []
    assert result.items[0].native_id == "1"


def test_missing_album_is_nullable_not_an_empty_sentinel():
    assert grouping_key(
        Track(id="1", title="Title", artist="Artist", album=None)
    ) is None
    assert grouping_key(
        Track(id="2", title="Title", artist="Artist", album="")
    ) is None


def test_album_tracks_can_be_embedded_on_the_album_object():
    class EmbeddedAlbumPlatform:
        name = "spotify"

        def album(self, native_id):
            return make_album(native_id, tracks=(make_track("t1"),))

        def cover_url(self, item):
            return None

    result = collect(
        "https://open.spotify.com/album/a1",
        platforms={"spotify": EmbeddedAlbumPlatform()},
    )

    assert result.failures == []
    assert [track.native_id for track in result.items[0].tracks] == ["t1"]


def test_nullable_album_round_trips_through_queue_v2(tmp_path):
    queue = SqliteQueue(tmp_path / "queue.sqlite3")
    try:
        queue.add_occurrences(
            [
                WantedOccurrence.direct(
                    Track(id="1", title="Title", artist="Artist", album=None)
                )
            ]
        )
        assert queue.occurrences()[0].track.album is None
    finally:
        queue.close()


def test_shared_text_helpers_keep_the_matcher_contract():
    assert normalize(None) == ""
    assert normalize("حبیبه") != ""
    assert clean_title("Hey You - 2011 Remastered Version") == "Hey You"
    assert clean_album(None) == ""
    assert (
        clean_album("La La Land (Original Motion Picture Soundtrack)")
        == "La La Land"
    )
    assert clean_album_tag("Papercuts [24Bit/192kHz]") == "Papercuts"
    assert clean_album_tag("Head Above Water (MORA Hi Res)") == "Head Above Water"
    assert clean_album_tag("Savages {The.Pheonix}") == "Savages"
    assert clean_album_tag("Album (FLAC)") == "Album"
    assert clean_album_tag("Album [WEB]") == "Album"
    assert clean_album_tag("Album (Spider Web)") == "Album (Spider Web)"
    assert clean_album_tag("Album (Shape)") == "Album (Shape)"
    # Edition wording identifies the source release and must survive.
    assert (
        clean_album_tag("Fallen (Deluxe Edition / Remastered 2023)")
        == "Fallen (Deluxe Edition / Remastered 2023)"
    )
    assert similarity("", "anything") == 0.0
    assert duration_score(None, 100) == 0.5
    assert duration_score(100, 101) == 1.0
    assert duration_score(100, 104) == 0.6
    assert duration_score(100, 110) == 0.0


def test_intake_never_imports_or_calls_streaming_credentials():
    package = Path(intake.__file__).parent
    forbidden_names = {
        "stream",
        "qualities",
        "has_login",
        "ensure_login",
        "DEEZER_ARL",
    }
    forbidden_modules = {
        "jukebox.stream",
        "jukebox.source",
        "jukebox.engine",
        "jukebox.match",
        "jukebox.qobuz",
        "jukebox.tidal",
        "jukebox.deezer",
    }

    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in forbidden_modules, path
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert module not in forbidden_modules, path
                for alias in node.names:
                    assert alias.name not in forbidden_names, path
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names, path
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_names, path
