import httpx
import pytest

from jukebox import tags
from jukebox.bytesource import ByteResponse, ByteSource, HttpByteSource


class TrackingChunks:
    def __init__(self, payload: bytes, on_close):
        self._done = False
        self._payload = payload
        self._on_close = on_close

    def __iter__(self):
        return self

    def __next__(self):
        if self._done:
            raise StopIteration
        self._done = True
        return self._payload

    def close(self):
        self._on_close()


class ChunkSource(ByteSource):
    def __init__(self, payload: bytes, *, status: int = 200, length=None):
        self.payload = payload
        self.status = status
        self.length = length
        self.closed = False

    def stream(self, url: str, start: int) -> ByteResponse:
        return ByteResponse(
            status=self.status,
            length=self.length,
            chunks=TrackingChunks(self.payload, self._mark_closed),
        )

    def _mark_closed(self):
        self.closed = True


def test_http_byte_source_does_not_return_error_body_and_cover_rejects_it():
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(404, text="<html>not found</html>")
        )
    )
    with HttpByteSource(client=client) as source:
        response = source.stream("https://example.com/cover.jpg", 0)
        assert response.status == 404
        assert list(response.chunks) == []
        with pytest.raises(ValueError):
            tags._cover_bytes("https://example.com/cover.jpg", source)
    client.close()


def test_cover_bytes_rejects_http_error_status_even_with_body():
    source = ChunkSource(b"\xff\xd8\xff\xe0notfound", status=500)
    with pytest.raises(ValueError):
        tags._cover_bytes("https://example.com/cover.jpg", source)
    assert source.closed


def test_cover_bytes_rejects_oversized_bodies():
    limit = tags._MAX_COVER_BYTES
    declared = ChunkSource(b"", length=limit + 1)
    with pytest.raises(ValueError):
        tags._cover_bytes("https://example.com/cover.jpg", declared)
    assert declared.closed

    body = b"\xff\xd8\xff" + b"x" * limit
    streamed = ChunkSource(body)
    with pytest.raises(ValueError):
        tags._cover_bytes("https://example.com/cover.jpg", streamed)
    assert streamed.closed


def test_cover_bytes_rejects_non_image_payload():
    source = ChunkSource(b"<html>ok</html>")
    with pytest.raises(ValueError):
        tags._cover_bytes("https://example.com/cover.jpg", source)
    assert source.closed


def test_byte_response_close_and_context_manager_close_chunks():
    closed = []

    response = ByteResponse(
        status=200,
        length=1,
        chunks=TrackingChunks(b"x", lambda: closed.append(True)),
    )
    with response:
        pass
    assert closed == [True]


def test_http_byte_source_close_is_idempotent_and_rejects_new_streams():
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b""))
    )
    source = HttpByteSource(client=client)
    source.close()
    source.close()
    with pytest.raises(RuntimeError):
        source.stream("https://example.com/a", 0)
    client.close()
