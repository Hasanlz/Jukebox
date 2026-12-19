import httpx
import pytest

from jukebox.deezer._search import enrich_occurrences
from jukebox.domain import Track
from jukebox.queue._model import WantedOccurrence


def occurrence(*, title="In the End", artist="Linkin Park", duration=216):
    return WantedOccurrence.direct(
        Track(
            id="t1",
            title=title,
            artist=artist,
            duration_seconds=duration,
            platform="spotify",
            native_id="t1",
        )
    )


def row(title, artist, album, duration=216):
    return {
        "title": title,
        "duration": duration,
        "artist": {"name": artist},
        "album": {"title": album},
    }


@pytest.mark.parametrize("status", (403, 404, 429))
def test_a_non_200_for_one_track_does_not_disable_later_enrichment(status):
    calls = []

    def handler(request):
        query = request.url.params.get("q", "")
        calls.append(query)
        if "Bad" in query and query.startswith("artist:"):
            return httpx.Response(status, json={"error": {"message": "no data"}})
        if "Bad" in query:
            return httpx.Response(
                200,
                json={
                    "data": [
                        row("Song", "Bad Artist", "Good Album", duration=100)
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    row("Song2", "Good Artist", "Good Album2", duration=100)
                ]
            },
        )

    res = enrich_occurrences(
        [
            occurrence(title="Song", artist="Bad Artist", duration=100),
            occurrence(title="Song2", artist="Good Artist", duration=100),
        ],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert [item.track.album for item in res] == [None, "Good Album2"]
    assert len(calls) == 2
