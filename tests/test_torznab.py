"""Offline tests for the Torznab client.

Every test uses ``httpx.MockTransport``; no real Prowlarr, Jackett or tracker
is contacted.  The fixtures are captured-shape documents, one per dialect.
"""

import json
import logging

import httpx
import pytest

from jukebox.domain import Release, Track
from jukebox.queue import InMemoryQueue, SqliteQueue
from jukebox.queue._model import Candidate, WantedOccurrence, release_to_dict
from jukebox.torrent import (
    DEFAULT_CATEGORIES,
    IndexerError,
    LiveTorznab,
    LiveTorznabPool,
    parse_torznab,
    redact,
    split_indexer_urls,
    torznab_from_url,
)

SECRET = "s3cr3t-indexer-key"
PROWLARR_URL = "http://prowlarr:9696/1/api"
JACKETT_URL = (
    "http://jackett:9117/api/v2.0/indexers/all/results/torznab/api"
)

HASH_A = "0123456789ABCDEF0123456789ABCDEF01234567"
HASH_B = "89abcdef0123456789abcdef0123456789abcdef"
HASH_C = "fedcba9876543210fedcba9876543210fedcba98"
HASH_D = "aaaabbbbccccddddeeeeffff0000111122223333"
HASH_E = "1111222233334444555566667777888899990000"

PROWLARR_FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:atom="http://www.w3.org/2005/Atom"
     xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel>
    <title>Prowlarr</title>
    <item>
      <title>Artist One - Album One (2019) [FLAC 24-96]</title>
      <guid isPermaLink="true">https://prowlarr.example/details/1</guid>
      <link>https://prowlarr.example/download?apikey={SECRET}&amp;link=abc</link>
      <pubDate>Sun, 29 Nov 2026 10:00:00 +0000</pubDate>
      <enclosure url="https://prowlarr.example/download?apikey={SECRET}&amp;link=abc"
                 length="123456" type="application/x-bittorrent" />
      <torznab:attr name="category" value="3040" />
      <torznab:attr name="size" value="123456" />
      <torznab:attr name="seeders" value="12" />
      <torznab:attr name="peers" value="3" />
      <torznab:attr name="infohash" value="{HASH_A}" />
      <torznab:attr name="magneturl"
                    value="magnet:?xt=urn:btih:{HASH_A.lower()}&amp;dn=Album" />
      <prowlarrindexer id="1">Tracker One</prowlarrindexer>
    </item>
    <item>
      <title>Artist Two - Single (2020) [FLAC 16-44]</title>
      <guid>https://prowlarr.example/details/2</guid>
      <link>magnet:?xt=urn:btih:{HASH_B}&amp;dn=Single</link>
      <torznab:attr name="category" value="3040" />
      <torznab:attr name="infohash" value="{HASH_B}" />
      <prowlarrindexer id="2">Tracker Two</prowlarrindexer>
    </item>
    <item>
      <title>Some Movie 2024 1080p BluRay</title>
      <guid>https://prowlarr.example/details/3</guid>
      <link>https://prowlarr.example/download?apikey={SECRET}&amp;link=movie</link>
      <enclosure url="https://prowlarr.example/download?apikey={SECRET}&amp;link=movie"
                 length="999999" type="application/x-bittorrent" />
      <torznab:attr name="category" value="2000" />
      <torznab:attr name="seeders" value="99" />
      <torznab:attr name="infohash" value="{HASH_C}" />
      <prowlarrindexer id="3">Tracker Three</prowlarrindexer>
    </item>
    <item>
      <title>Artist Three - Album Three (2021) [MP3 320]</title>
      <guid>https://prowlarr.example/details/4</guid>
      <link>https://prowlarr.example/download?apikey={SECRET}&amp;link=mp3</link>
      <enclosure url="https://prowlarr.example/download?apikey={SECRET}&amp;link=mp3"
                 length="55555" type="application/x-bittorrent" />
      <torznab:attr name="category" value="3010" />
      <torznab:attr name="size" value="55555" />
      <torznab:attr name="seeders" value="4" />
      <torznab:attr name="peers" value="1" />
      <torznab:attr name="infohash" value="{HASH_D}" />
      <prowlarrindexer id="4">Tracker Four</prowlarrindexer>
    </item>
    <item>
      <title>Artist One - Album One duplicate without magnet</title>
      <guid>https://prowlarr.example/details/5</guid>
      <link>https://prowlarr.example/download?apikey={SECRET}&amp;link=dup</link>
      <enclosure url="https://prowlarr.example/download?apikey={SECRET}&amp;link=dup"
                 length="123456" type="application/x-bittorrent" />
      <torznab:attr name="category" value="3040" />
      <torznab:attr name="seeders" value="100" />
      <torznab:attr name="infohash" value="{HASH_A.lower()}" />
      <prowlarrindexer id="5">Tracker Five</prowlarrindexer>
    </item>
  </channel>
</rss>
"""

JACKETT_FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
  <channel>
    <title>Jackett</title>
    <item>
      <title>Jackett Artist - Jackett Album (2018) [FLAC]</title>
      <guid>https://tracker.example/details/1</guid>
      <link>https://tracker.example/download.php?id=1&amp;passkey=tracker-pass</link>
      <size>987654</size>
      <enclosure url="https://tracker.example/download.php?id=1&amp;passkey=tracker-pass"
                 length="987654" type="application/x-bittorrent" />
      <newznab:attr name="category" value="3040" />
      <newznab:attr name="seeders" value="7" />
      <newznab:attr name="leechers" value="2" />
      <newznab:attr name="infohash" value="{HASH_E}" />
      <jackettindexer id="tracker">Tracker Two</jackettindexer>
    </item>
    <item>
      <title>Jackett Artist - No Health (2017) [FLAC]</title>
      <guid>https://tracker.example/details/2</guid>
      <link>https://tracker.example/download.php?id=2&amp;passkey=tracker-pass</link>
      <size>111111</size>
      <newznab:attr name="category" value="3040" />
      <newznab:attr name="infohash" value="{HASH_B}" />
      <jackettindexer id="tracker">Tracker Three</jackettindexer>
    </item>
    <item>
      <title>Jackett Text Category (2016) [FLAC]</title>
      <guid>https://tracker.example/details/3</guid>
      <link>https://tracker.example/download.php?id=3&amp;passkey=tracker-pass</link>
      <category>Audio &gt; Lossless</category>
      <newznab:attr name="seeders" value="1" />
      <newznab:attr name="infohash" value="{HASH_C}" />
      <jackettindexer id="tracker">Tracker Four</jackettindexer>
    </item>
    <item>
      <title>Jackett Movie (2015) 720p</title>
      <guid>https://tracker.example/details/4</guid>
      <link>https://tracker.example/download.php?id=4&amp;passkey=tracker-pass</link>
      <category>Movies</category>
      <newznab:attr name="seeders" value="3" />
      <newznab:attr name="infohash" value="{HASH_D}" />
      <jackettindexer id="tracker">Tracker Five</jackettindexer>
    </item>
  </channel>
</rss>
"""

DUPLICATE_FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel>
    <title>Duplicates</title>
    <item>
      <title>no magnet, many seeders</title>
      <link>https://indexer.example/1.torrent</link>
      <torznab:attr name="category" value="3040" />
      <torznab:attr name="seeders" value="100" />
      <torznab:attr name="infohash" value="{HASH_A}" />
    </item>
    <item>
      <title>magnet, few seeders</title>
      <link>magnet:?xt=urn:btih:{HASH_A.lower()}</link>
      <torznab:attr name="category" value="3040" />
      <torznab:attr name="seeders" value="1" />
      <torznab:attr name="infohash" value="{HASH_A.lower()}" />
    </item>
    <item>
      <title>magnet, healthy</title>
      <link>magnet:?xt=urn:btih:{HASH_A}&amp;dn=healthy</link>
      <torznab:attr name="category" value="3040" />
      <torznab:attr name="seeders" value="50" />
      <torznab:attr name="infohash" value="{HASH_A.lower()}" />
    </item>
  </channel>
</rss>
"""

EMPTY_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Empty</title></channel></rss>
"""


def make_client(
    handler,
    *,
    url: str = PROWLARR_URL,
    api_key: str = SECRET,
    **kwargs,
) -> LiveTorznab:
    return LiveTorznab(
        url,
        api_key,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
        **kwargs,
    )


def feed_handler(body: str, seen: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["request"] = request
        return httpx.Response(200, text=body)

    return handler


def test_prowlarr_and_jackett_endpoints_use_the_same_client():
    for url, body, expected in (
        (PROWLARR_URL, PROWLARR_FEED, "Artist One - Album One (2019) [FLAC 24-96]"),
        (JACKETT_URL, JACKETT_FEED, "Jackett Artist - Jackett Album (2018) [FLAC]"),
    ):
        releases = make_client(feed_handler(body), url=url).search("album")

        assert releases
        assert expected in {release.title for release in releases}


def test_base_url_keyword_is_accepted():
    client = LiveTorznab(
        base_url=PROWLARR_URL,
        api_key=SECRET,
        http=httpx.Client(
            transport=httpx.MockTransport(feed_handler(EMPTY_FEED))
        ),
        sleep=lambda _: None,
    )

    assert client.search("album") == []


def test_search_sends_torznab_parameters():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = request.url.params
        return httpx.Response(200, text=PROWLARR_FEED)

    make_client(handler, limit=100).search("Artist One Album", limit=5)

    params = seen["params"]
    assert params["t"] == "search"
    assert params["q"] == "Artist One Album"
    assert params["cat"] == ",".join(DEFAULT_CATEGORIES)
    assert params["extended"] == "1"
    assert params["limit"] == "5"
    assert params["apikey"] == SECRET


def test_parses_prowlarr_torznab_attributes():
    releases = make_client(feed_handler(PROWLARR_FEED)).search("album")
    by_title = {release.title: release for release in releases}

    release = by_title["Artist One - Album One (2019) [FLAC 24-96]"]
    assert release.indexer == "Tracker One"
    assert release.guid == "https://prowlarr.example/details/1"
    assert release.info_hash == HASH_A.lower()
    assert release.magnet_url is not None
    assert release.magnet_url.startswith("magnet:?xt=urn:btih:")
    assert release.torrent_url is not None
    assert "apikey=[redacted]" in release.torrent_url
    assert SECRET not in release.torrent_url
    assert release.size == 123456
    assert release.seeders == 12
    assert release.peers == 3
    assert release.categories == ("3040",)
    assert release.publish_date == "Sun, 29 Nov 2026 10:00:00 +0000"


def test_parses_jackett_newznab_dialect_and_missing_fields():
    releases = make_client(feed_handler(JACKETT_FEED), url=JACKETT_URL).search(
        "album"
    )
    by_title = {release.title: release for release in releases}

    healthy = by_title["Jackett Artist - Jackett Album (2018) [FLAC]"]
    assert healthy.indexer == "Tracker Two"
    assert healthy.size == 987654  # from the <size> element
    assert healthy.seeders == 7
    assert healthy.peers == 2  # leechers fallback
    assert healthy.info_hash == HASH_E.lower()
    assert "passkey=tracker-pass" in healthy.torrent_url

    unknown_health = by_title["Jackett Artist - No Health (2017) [FLAC]"]
    assert unknown_health.seeders is None
    assert unknown_health.peers is None
    assert unknown_health.size == 111111

    text_category = by_title["Jackett Text Category (2016) [FLAC]"]
    assert text_category.categories == ("Audio > Lossless",)
    assert text_category.size is None
    assert text_category.torrent_url is not None


def test_magnet_only_result_keeps_magnet_and_no_torrent_url():
    releases = make_client(feed_handler(PROWLARR_FEED)).search("single")
    release = next(item for item in releases if item.title.startswith("Artist Two"))

    assert release.magnet_url is not None
    assert release.magnet_url.startswith("magnet:")
    assert release.torrent_url is None
    assert release.info_hash == HASH_B.lower()
    assert release.seeders is None
    assert release.size is None


def test_duplicate_hashes_collapse_preferring_magnet_then_seeders():
    releases = make_client(feed_handler(DUPLICATE_FEED)).search("album")

    assert len(releases) == 1
    winner = releases[0]
    assert winner.title == "magnet, healthy"
    assert winner.seeders == 50
    assert winner.magnet_url is not None


def test_category_filtering_drops_non_music_even_if_tracker_ignores_cat():
    releases = make_client(feed_handler(PROWLARR_FEED)).search("album")
    titles = {release.title for release in releases}

    assert "Some Movie 2024 1080p BluRay" not in titles
    assert "Artist Three - Album Three (2021) [MP3 320]" in titles


def test_category_override_requests_and_filters_one_category():
    seen: dict = {}
    releases = make_client(
        feed_handler(PROWLARR_FEED, seen), categories=("3040",)
    ).search("album")

    assert seen["request"].url.params["cat"] == "3040"
    assert releases
    assert all("3040" in release.categories for release in releases)
    assert not any("MP3" in release.title for release in releases)


def test_empty_categories_disable_request_and_filter():
    seen: dict = {}
    releases = make_client(
        feed_handler(PROWLARR_FEED, seen), categories=()
    ).search("album")

    assert "cat" not in seen["request"].url.params
    assert any("Movie" in release.title for release in releases)


def test_category_string_configuration_is_accepted():
    seen: dict = {}
    releases = make_client(
        feed_handler(PROWLARR_FEED, seen), categories="3040"
    ).search("album")

    assert seen["request"].url.params["cat"] == "3040"
    assert releases
    assert all("3040" in release.categories for release in releases)


def test_comma_separated_category_attributes_are_split_and_filtered():
    body = """<rss version="2.0"
        xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
      <item><title>music</title><link>magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567</link>
        <torznab:attr name="category" value="3000,3040" /></item>
      <item><title>movie</title><link>magnet:?xt=urn:btih:89abcdef0123456789abcdef0123456789abcdef</link>
        <torznab:attr name="category" value="2000,2010" /></item>
    </channel></rss>"""

    releases = make_client(feed_handler(body)).search("album")

    assert [release.title for release in releases] == ["music"]
    assert releases[0].categories == ("3000", "3040")


def test_empty_result_is_not_an_error():
    assert make_client(feed_handler(EMPTY_FEED)).search("nothing") == []


def test_429_is_retried_then_succeeds():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.25"})
        return httpx.Response(200, text=PROWLARR_FEED)

    client = make_client(handler, retries=2)
    client._sleep = sleeps.append
    releases = client.search("album")

    assert attempts == 2
    assert sleeps == [0.25]
    assert releases


def test_5xx_retries_are_bounded_then_raise():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    with pytest.raises(IndexerError, match="HTTP 503 after 3 attempts") as info:
        make_client(handler, retries=2).search("album")

    assert attempts == 3
    assert info.value.retryable is True


def test_transport_error_is_retryable_and_bounded():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(IndexerError) as info:
        make_client(handler, retries=1).search("album")

    assert attempts == 2
    assert info.value.retryable is True
    assert "ConnectError" in str(info.value)


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_stop_immediately_with_key_hint(status):
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(status)

    with pytest.raises(
        IndexerError, match="indexer error: check TORRENT_INDEXER_API_KEY"
    ) as info:
        make_client(handler, retries=3).search("album")

    assert attempts == 1
    assert info.value.retryable is False


def test_malformed_xml_raises_with_short_excerpt():
    body = "<rss><channel><item><title>broken"

    with pytest.raises(IndexerError, match="malformed XML response") as info:
        make_client(feed_handler(body)).search("album")

    assert "broken" in str(info.value)
    assert len(str(info.value)) < 400


def test_error_xml_is_reported_without_retry():
    body = '<error code="102" description="Invalid API key" />'

    with pytest.raises(
        IndexerError, match="check TORRENT_INDEXER_API_KEY"
    ):
        make_client(feed_handler(body), retries=3).search("album")


def test_non_rss_document_is_not_treated_as_an_empty_result():
    body = "<html><body>login page</body></html>"

    with pytest.raises(IndexerError, match="not a Torznab RSS feed"):
        make_client(feed_handler(body)).search("album")


def test_pasted_endpoint_with_query_is_cleaned_and_key_sent_once():
    seen: dict = {}
    url = f"{PROWLARR_URL}?apikey={SECRET}&t=search&foo=bar"

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = request.url.params.multi_items()
        return httpx.Response(200, text=EMPTY_FEED)

    LiveTorznab(
        url,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    ).search("album")

    params = seen["params"]
    assert params.count(("apikey", SECRET)) == 1
    assert params.count(("t", "search")) == 1
    assert ("foo", "bar") in params


def test_api_key_never_reaches_logs_exceptions_release_or_queue(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="jukebox.torrent._indexer")

    releases = make_client(feed_handler(PROWLARR_FEED)).search("album")
    assert SECRET not in caplog.text

    for release in releases:
        assert SECRET not in repr(release)
        assert SECRET not in json.dumps(release_to_dict(release))

    track = Track(
        id="t1",
        title="Song",
        artist="Artist One",
        album="Album One",
        album_artist="Artist One",
        platform="spotify",
        native_id="t1",
    )
    queue = InMemoryQueue()
    report = queue.add_occurrences([WantedOccurrence.direct(track)])
    acquisition_id = report.added[0].acquisition_id
    queue.add_candidate(
        Candidate(acquisition_id=acquisition_id, release=releases[0])
    )
    stored = queue.candidates(acquisition_id)[0].release
    assert SECRET not in json.dumps(release_to_dict(stored))

    sqlite = SqliteQueue(tmp_path / "queue.sqlite3")
    sqlite.add_occurrences([WantedOccurrence.direct(track)])
    sqlite.add_candidate(
        Candidate(acquisition_id=acquisition_id, release=releases[0])
    )
    sqlite.close()
    assert SECRET.encode() not in (tmp_path / "queue.sqlite3").read_bytes()

    malformed = f'<rss apikey="{SECRET}"><channel>'
    with pytest.raises(IndexerError) as info:
        make_client(feed_handler(malformed)).search("album")
    assert SECRET not in str(info.value)


def test_negative_health_sentinel_is_unknown_not_zero():
    body = """<rss version="2.0"
        xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
      <item><title>sentinel</title>
        <link>magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567</link>
        <torznab:attr name="category" value="3040" />
        <torznab:attr name="seeders" value="-1" />
        <torznab:attr name="peers" value="-1" />
      </item>
    </channel></rss>"""

    release = make_client(feed_handler(body)).search("album")[0]

    assert release.seeders is None
    assert release.peers is None
    assert release.size is None


def test_parse_torznab_accepts_str_and_bytes():
    assert parse_torznab(EMPTY_FEED) == []
    assert parse_torznab(EMPTY_FEED.encode("utf-8")) == []


def test_redact_hides_secrets_and_credential_parameters():
    text = (
        f"https://indexer.example/api?apikey={SECRET}"
        "&passkey=abc123&pk=def456&x=1"
    )

    redacted = redact(text, SECRET)

    assert SECRET not in redacted
    assert "passkey=abc123" not in redacted
    assert "pk=def456" not in redacted
    assert "apikey=[redacted]" in redacted
    assert "x=1" in redacted


def test_authenticated_url_reinserts_key_without_storing_it():
    client = make_client(feed_handler(PROWLARR_FEED))
    release = client.search("album")[0]

    assert release.torrent_url is not None
    assert SECRET not in release.torrent_url
    assert SECRET in client.authenticated_url(release.torrent_url)
    assert client.authenticated_url(None) is None


# ---------------------------------------------------------------------------
# Issue #90: pool restores the API key of the originating endpoint
# ---------------------------------------------------------------------------


def test_pool_authenticated_url_uses_the_endpoint_the_url_belongs_to():
    pool = LiveTorznabPool(
        [
            LiveTorznab("http://prowlarr:9696/1/api", "KEY_ONE"),
            LiveTorznab("http://prowlarr:9696/2/api", "KEY_TWO"),
        ]
    )
    try:
        restored = pool.authenticated_url(
            "http://prowlarr:9696/2/api?t=download&apikey=[redacted]&link=abc"
        )
    finally:
        pool.close()

    assert restored is not None
    assert "apikey=KEY_TWO" in restored
    assert "KEY_ONE" not in restored


def test_pool_authenticated_url_binds_redaction_from_search_to_its_client():
    def feed(key: str, number: str) -> str:
        return f"""<rss version="2.0"
            xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
          <item><title>Album {number}</title>
            <link>https://tracker.example/download?apikey={key}&amp;link={number}</link>
            <torznab:attr name="category" value="3040" />
            <torznab:attr name="infohash" value="{'a' * 39}{number}" />
          </item>
        </channel></rss>"""

    first = make_client(
        feed_handler(feed("KEY_ONE", "1")),
        url="http://prowlarr:9696/1/api",
        api_key="KEY_ONE",
    )
    second = make_client(
        feed_handler(feed("KEY_TWO", "2")),
        url="http://prowlarr:9696/2/api",
        api_key="KEY_TWO",
    )
    pool = LiveTorznabPool([first, second])
    try:
        releases = {release.title: release for release in pool.search("Album")}
        assert "KEY_ONE" not in (releases["Album 1"].torrent_url or "")
        assert "KEY_TWO" not in (releases["Album 2"].torrent_url or "")

        restored_first = pool.authenticated_url(releases["Album 1"].torrent_url)
        restored_second = pool.authenticated_url(releases["Album 2"].torrent_url)
    finally:
        pool.close()

    assert restored_first is not None
    assert "apikey=KEY_ONE" in restored_first
    assert "KEY_TWO" not in restored_first
    assert restored_second is not None
    assert "apikey=KEY_TWO" in restored_second
    assert "KEY_ONE" not in restored_second


def test_pool_does_not_guess_a_key_for_an_unknown_url_with_distinct_keys():
    pool = LiveTorznabPool(
        [
            LiveTorznab("http://prowlarr:9696/1/api", "KEY_ONE"),
            LiveTorznab("http://prowlarr:9696/2/api", "KEY_TWO"),
        ]
    )
    url = "https://elsewhere.example/download?apikey=[redacted]&link=x"
    try:
        restored = pool.authenticated_url(url)
    finally:
        pool.close()

    assert restored == url


def test_pool_restores_a_url_outside_its_endpoints_when_the_key_is_shared():
    pool = LiveTorznabPool(
        [
            LiveTorznab("http://prowlarr:9696/1/api", "SHARED_KEY"),
            LiveTorznab("http://prowlarr:9696/2/api", "SHARED_KEY"),
        ]
    )
    try:
        restored = pool.authenticated_url(
            "https://elsewhere.example/download?apikey=[redacted]&link=x"
        )
    finally:
        pool.close()

    assert restored is not None
    assert "apikey=SHARED_KEY" in restored


CAPS = """<?xml version="1.0" encoding="UTF-8"?>
<caps>
  <server version="1.0" />
  <searching><search available="yes" supportedParams="q" /></searching>
</caps>
"""


def test_caps_validates_the_endpoint_once():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = request.url.params
        return httpx.Response(200, text=CAPS)

    make_client(handler).caps()

    assert seen["params"]["t"] == "caps"
    assert seen["params"]["apikey"] == SECRET


def test_caps_reports_a_rejected_key():
    client = make_client(lambda request: httpx.Response(401, text="nope"))

    with pytest.raises(IndexerError, match="TORRENT_INDEXER_API_KEY"):
        client.caps()


def test_caps_reports_a_non_torznab_document():
    client = make_client(
        lambda request: httpx.Response(
            200, text="<html><body>login page</body></html>"
        )
    )

    with pytest.raises(IndexerError, match="capabilities"):
        client.caps()


# ---------------------------------------------------------------------------
# Multiple endpoints (Prowlarr exposes one endpoint per indexer)
# ---------------------------------------------------------------------------


class FakeIndexer:
    def __init__(self, releases=(), error: Exception | None = None) -> None:
        self.releases = list(releases)
        self.error = error
        self.queries: list[str] = []

    def search(self, query, categories=None, limit=None):
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return list(self.releases)


def plain_release(title: str, info_hash: str, seeders: int = 1) -> Release:
    return Release(title=title, info_hash=info_hash, seeders=seeders)


def test_split_indexer_urls_accepts_newlines_and_semicolons():
    single = "http://prowlarr:9696/4/api"
    assert split_indexer_urls(single) == (single,)
    assert split_indexer_urls("") == ()
    assert split_indexer_urls(None) == ()

    two = "http://prowlarr:9696/4/api\nhttp://prowlarr:9696/2/api"
    assert split_indexer_urls(two) == (
        "http://prowlarr:9696/4/api",
        "http://prowlarr:9696/2/api",
    )

    many = "http://a/1/api;http://a/2/api  http://a/3/api"
    assert split_indexer_urls(many) == (
        "http://a/1/api",
        "http://a/2/api",
        "http://a/3/api",
    )


def test_split_indexer_urls_keeps_commas_inside_a_query():
    # A pasted Torznab URL may carry cat=3000,3010; that comma is not an
    # endpoint separator.
    url = "http://prowlarr:9696/1/api?cat=3000,3010"
    assert split_indexer_urls(url) == (url,)


def test_pool_searches_every_endpoint_and_merges_the_results():
    first = FakeIndexer([plain_release("One", HASH_A)])
    second = FakeIndexer([plain_release("Two", HASH_B)])
    pool = LiveTorznabPool([first, second])

    releases = pool.search("Album")

    assert {release.title for release in releases} == {"One", "Two"}
    assert first.queries == ["Album"]
    assert second.queries == ["Album"]


def test_pool_deduplicates_the_same_info_hash():
    healthier = plain_release("Same", HASH_A, seeders=20)
    weaker = plain_release("Same", HASH_A, seeders=2)
    pool = LiveTorznabPool(
        [FakeIndexer([weaker]), FakeIndexer([healthier])]
    )

    releases = pool.search("Album")

    assert len(releases) == 1
    assert releases[0].seeders == 20


def test_one_dead_endpoint_does_not_hide_the_healthy_one():
    dead = FakeIndexer(error=IndexerError("indexer error: HTTP 429"))
    alive = FakeIndexer([plain_release("Kept", HASH_A)])
    pool = LiveTorznabPool([dead, alive])

    releases = pool.search("Album")

    assert [release.title for release in releases] == ["Kept"]


def test_pool_raises_only_when_every_endpoint_fails():
    dead_one = FakeIndexer(error=IndexerError("indexer error: HTTP 429"))
    dead_two = FakeIndexer(error=IndexerError("indexer error: HTTP 500"))
    pool = LiveTorznabPool([dead_one, dead_two])

    with pytest.raises(IndexerError, match="429"):
        pool.search("Album")


def test_torznab_from_url_returns_a_single_client_or_a_pool():
    one = torznab_from_url(PROWLARR_URL, SECRET)
    assert isinstance(one, LiveTorznab)
    one.close()

    pool = torznab_from_url(
        f"{PROWLARR_URL}\nhttp://prowlarr:9696/2/api", SECRET
    )
    assert isinstance(pool, LiveTorznabPool)
    pool.close()


def test_pool_cools_down_a_rate_limited_endpoint_instead_of_stalling():
    now = [0.0]
    limited = FakeIndexer(
        error=IndexerError("indexer error: HTTP 429", retryable=True)
    )
    alive = FakeIndexer([plain_release("Kept", HASH_A)])
    pool = LiveTorznabPool(
        [limited, alive], cooldown=60.0, clock=lambda: now[0]
    )

    assert [release.title for release in pool.search("one")] == ["Kept"]
    assert len(limited.queries) == 1

    # Within the cooldown the rate-limited endpoint is not asked again.
    assert [release.title for release in pool.search("two")] == ["Kept"]
    assert len(limited.queries) == 1

    # After it expires the endpoint gets another chance.
    now[0] = 61.0
    assert [release.title for release in pool.search("three")] == ["Kept"]
    assert len(limited.queries) == 2


def test_pool_probes_a_cooling_endpoint_when_the_live_ones_are_empty():
    # A timeout on the only endpoint that indexes a release must not turn
    # into a false "no release found" for every query during the cooldown.
    now = [0.0]
    limited = FakeIndexer(
        error=IndexerError("indexer error: ReadTimeout", retryable=True)
    )
    alive = FakeIndexer([])
    pool = LiveTorznabPool(
        [limited, alive], cooldown=60.0, clock=lambda: now[0]
    )

    assert pool.search("one") == []
    assert len(limited.queries) == 1

    # The endpoint has recovered but is still inside its cooldown.  Because
    # the live endpoint answers with nothing, the pool asks it again.
    limited.error = None
    limited.releases = [plain_release("Only Here", HASH_B)]
    assert [release.title for release in pool.search("two")] == ["Only Here"]
    assert len(limited.queries) == 2

    # A successful probe clears the cooldown; the endpoint is active again.
    assert [release.title for release in pool.search("three")] == ["Only Here"]
    assert len(limited.queries) == 3


def test_pool_does_not_probe_a_cooling_endpoint_when_live_results_exist():
    now = [0.0]
    limited = FakeIndexer(
        error=IndexerError("indexer error: HTTP 429", retryable=True)
    )
    alive = FakeIndexer([])
    pool = LiveTorznabPool(
        [limited, alive], cooldown=60.0, clock=lambda: now[0]
    )

    assert pool.search("one") == []
    assert len(limited.queries) == 1

    # A healthy endpoint now has the answer, so the cooling endpoint is left
    # alone for the rest of its cooldown.
    alive.releases = [plain_release("Kept", HASH_A)]
    assert [release.title for release in pool.search("two")] == ["Kept"]
    assert len(limited.queries) == 1


def test_pool_client_retry_after_is_capped_to_a_short_wait():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "60"})

    client = make_client(handler, retries=1, max_retry_delay=2.0)
    client._sleep = sleeps.append

    with pytest.raises(IndexerError, match="429"):
        client.search("album")

    assert attempts == 2
    assert sleeps == [2.0]


# ---------------------------------------------------------------------------
# Issue #87: malformed hashes and numeric attributes are rejected safely
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_hash",
    [
        "not-a-hash",
        "z" * 40,
        "0" * 32,
        "0123456789abcdef0123456789abcdef0123456g",
    ],
)
def test_invalid_infohash_attribute_falls_back_to_valid_magnet_hash(bad_hash):
    body = f"""<rss version="2.0"
        xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
      <item><title>Album</title>
        <link>magnet:?xt=urn:btih:{HASH_A}&amp;dn=Album</link>
        <torznab:attr name="category" value="3040" />
        <torznab:attr name="infohash" value="{bad_hash}" />
      </item>
    </channel></rss>"""

    release = parse_torznab(body)[0]

    assert release.info_hash == HASH_A.lower()


def test_invalid_infohash_without_a_magnet_becomes_none():
    body = """<rss version="2.0"
        xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
      <item><title>Album</title>
        <link>https://indexer.example/download/1.torrent</link>
        <torznab:attr name="category" value="3040" />
        <torznab:attr name="infohash" value="not-a-hash" />
      </item>
    </channel></rss>"""

    release = parse_torznab(body)[0]

    assert release.info_hash is None
    assert release.torrent_url == "https://indexer.example/download/1.torrent"


def test_non_finite_numeric_attributes_do_not_raise():
    body = """<rss version="2.0"
        xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
      <item><title>Album</title>
        <link>magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567</link>
        <size>nan</size>
        <torznab:attr name="category" value="3040" />
        <torznab:attr name="size" value="inf" />
        <torznab:attr name="seeders" value="-inf" />
        <torznab:attr name="peers" value="nan" />
      </item>
    </channel></rss>"""

    release = parse_torznab(body)[0]

    assert release.size is None
    assert release.seeders is None
    assert release.peers is None
