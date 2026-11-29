import httpx
import pytest

from qobuz_downloader.intake import (
    Route,
    is_short_url,
    parse_url,
    platform_for_host,
    resolve_short_url,
    route,
)

SPOTIFY_TRACK = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
SPOTIFY_ALBUM = "https://open.spotify.com/album/6JWc4iAiJ9FjyK0B59ABb4"
SPOTIFY_ARTIST = "https://open.spotify.com/artist/06HL4z0CvFAxyc27GXpf02"
SPOTIFY_PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"

QOBUZ_TRACK = "https://open.qobuz.com/track/12345678"
QOBUZ_ALBUM = "https://open.qobuz.com/album/0060254746222"
QOBUZ_ARTIST = "https://open.qobuz.com/artist/123456"
QOBUZ_PLAYLIST = "https://open.qobuz.com/playlist/987654"

DEEZER_TRACK = "https://www.deezer.com/track/417538262"
DEEZER_ALBUM = "https://www.deezer.com/album/142250372"
DEEZER_ARTIST = "https://www.deezer.com/artist/4050205"
DEEZER_PLAYLIST = "https://www.deezer.com/playlist/1257694562"

TIDAL_TRACK = "https://tidal.com/track/233554206"
TIDAL_ALBUM = "https://tidal.com/album/180042924"
TIDAL_ARTIST = "https://tidal.com/artist/7804"
TIDAL_PLAYLIST = (
    "https://tidal.com/playlist/3f2d9c1a-1111-2222-3333-444455556666"
)


@pytest.mark.parametrize(
    "url,expected",
    [
        (SPOTIFY_TRACK, Route("spotify", "track", "4uLU6hMCjMI75M1A2tKUQC")),
        (SPOTIFY_ALBUM, Route("spotify", "album", "6JWc4iAiJ9FjyK0B59ABb4")),
        (SPOTIFY_ARTIST, Route("spotify", "artist", "06HL4z0CvFAxyc27GXpf02")),
        (SPOTIFY_PLAYLIST, Route("spotify", "playlist", "37i9dQZF1DXcBWIGoYBM5M")),
        (QOBUZ_TRACK, Route("qobuz", "track", "12345678")),
        (QOBUZ_ALBUM, Route("qobuz", "album", "0060254746222")),
        (QOBUZ_ARTIST, Route("qobuz", "artist", "123456")),
        (QOBUZ_PLAYLIST, Route("qobuz", "playlist", "987654")),
        (DEEZER_TRACK, Route("deezer", "track", "417538262")),
        (DEEZER_ALBUM, Route("deezer", "album", "142250372")),
        (DEEZER_ARTIST, Route("deezer", "artist", "4050205")),
        (DEEZER_PLAYLIST, Route("deezer", "playlist", "1257694562")),
        (TIDAL_TRACK, Route("tidal", "track", "233554206")),
        (TIDAL_ALBUM, Route("tidal", "album", "180042924")),
        (TIDAL_ARTIST, Route("tidal", "artist", "7804")),
        (
            TIDAL_PLAYLIST,
            Route(
                "tidal",
                "playlist",
                "3f2d9c1a-1111-2222-3333-444455556666",
            ),
        ),
    ],
)
def test_all_platform_kind_combinations_route(url, expected):
    assert route(url) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://open.spotify.com/intl-de/track/abc123",
            Route("spotify", "track", "abc123"),
        ),
        (
            "https://open.spotify.com/intl-pt/album/abc123",
            Route("spotify", "album", "abc123"),
        ),
        (
            "https://open.spotify.com/intl-fr/artist/abc123",
            Route("spotify", "artist", "abc123"),
        ),
        (
            "https://open.spotify.com/intl-es/playlist/abc123",
            Route("spotify", "playlist", "abc123"),
        ),
        (
            "https://www.qobuz.com/fr-fr/album/some-album-title/0060254746222",
            Route("qobuz", "album", "0060254746222"),
        ),
        (
            "https://www.qobuz.com/gb-en/track/some-track-title/12345678",
            Route("qobuz", "track", "12345678"),
        ),
        (
            "https://www.qobuz.com/us-en/interpreter/some-artist/123456",
            Route("qobuz", "artist", "123456"),
        ),
        (
            "https://open.qobuz.com/interpreter/123456",
            Route("qobuz", "artist", "123456"),
        ),
        (
            "https://play.qobuz.com/album/qxjbxh1dc3xyb",
            Route("qobuz", "album", "qxjbxh1dc3xyb"),
        ),
        (
            "https://www.qobuz.com/us-en/album/"
            "back-to-black-amy-winehouse/hd0b3sk0x1hub",
            Route("qobuz", "album", "hd0b3sk0x1hub"),
        ),
        (
            "https://www.qobuz.com/gb-en/album/back-to-black-hd0b3sk0x1hub",
            Route("qobuz", "album", "hd0b3sk0x1hub"),
        ),
        (
            "https://www.qobuz.com/de-de/playlist/some-playlist/987654",
            Route("qobuz", "playlist", "987654"),
        ),
        (
            "https://play.qobuz.com/album/0060254746222?utm_source=share",
            Route("qobuz", "album", "0060254746222"),
        ),
        (
            "https://qobuz.com/fr-fr/album/some-album-title/0060254746222/",
            Route("qobuz", "album", "0060254746222"),
        ),
        (
            "https://www.deezer.com/en/track/417538262",
            Route("deezer", "track", "417538262"),
        ),
        (
            "https://deezer.com/us/album/142250372/Some-Album-Slug",
            Route("deezer", "album", "142250372"),
        ),
        (
            "https://www.deezer.com/fr/artist/4050205",
            Route("deezer", "artist", "4050205"),
        ),
        (
            "https://deezer.com/en/playlist/1257694562",
            Route("deezer", "playlist", "1257694562"),
        ),
        (
            "https://tidal.com/browse/track/233554206",
            Route("tidal", "track", "233554206"),
        ),
        (
            "https://listen.tidal.com/album/180042924",
            Route("tidal", "album", "180042924"),
        ),
        (
            "https://tidal.com/us/artist/7804",
            Route("tidal", "artist", "7804"),
        ),
        (
            "https://www.tidal.com/browse/playlist/"
            "3f2d9c1a-1111-2222-3333-444455556666",
            Route(
                "tidal",
                "playlist",
                "3f2d9c1a-1111-2222-3333-444455556666",
            ),
        ),
    ],
)
def test_locale_and_share_shaped_urls_route_to_the_same_item(url, expected):
    assert route(url) == expected


def test_qobuz_numeric_id_wins_over_a_trailing_slug():
    route_ = route(
        "https://www.qobuz.com/fr-fr/album/not-the-id/0060254746222/another-slug"
    )
    assert route_.native_id == "0060254746222"


def test_unknown_host_and_missing_kind_are_rejected():
    with pytest.raises(ValueError):
        route("https://example.com/track/1")
    with pytest.raises(ValueError):
        route("https://open.spotify.com/")
    with pytest.raises(ValueError):
        route("https://open.spotify.com/track/")


def test_host_lookup_and_short_link_detection():
    assert platform_for_host("open.spotify.com") == "spotify"
    assert platform_for_host("listen.tidal.com") == "tidal"
    assert platform_for_host("unknown.example") is None
    assert is_short_url("https://spoti.fi/abc")
    assert is_short_url("https://deezer.page.link/abc")
    assert not is_short_url(SPOTIFY_TRACK)


def redirect_client(mapping):
    def handler(request: httpx.Request) -> httpx.Response:
        target = mapping.get(str(request.url))
        if target is None:
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": target})

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "short,canonical",
    [
        ("https://spotify.link/abc", SPOTIFY_TRACK),
        ("https://spoti.fi/abc", SPOTIFY_ALBUM),
        ("https://link.deezer.com/s/abc", DEEZER_TRACK),
        ("https://deezer.page.link/abc", DEEZER_ALBUM),
    ],
)
def test_short_links_resolve_to_the_same_route(short, canonical):
    with redirect_client({short: canonical}) as client:
        assert route(short, client=client) == route(canonical)


def test_short_link_can_hop_through_another_short_host():
    mapping = {
        "https://spoti.fi/one": "https://spotify.link/two",
        "https://spotify.link/two": SPOTIFY_TRACK,
    }
    with redirect_client(mapping) as client:
        assert route("https://spoti.fi/one", client=client) == route(SPOTIFY_TRACK)


def test_short_link_refuses_an_arbitrary_redirect_target():
    with redirect_client(
        {"https://spotify.link/evil": "https://evil.example/track/abc"}
    ) as client:
        with pytest.raises(ValueError, match="untrusted"):
            resolve_short_url("https://spotify.link/evil", client=client)


def test_short_link_without_a_redirect_is_an_error():
    with redirect_client({}) as client:
        with pytest.raises(ValueError, match="did not redirect"):
            resolve_short_url("https://spoti.fi/missing", client=client)


def test_parse_url_rejects_an_unresolved_short_link():
    with pytest.raises(ValueError, match="has not been resolved"):
        parse_url("https://spoti.fi/abc")
