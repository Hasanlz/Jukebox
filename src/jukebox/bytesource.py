"""A tiny streaming byte-source abstraction.

The importer uses it to fetch cover art over HTTP.  It is deliberately
independent of any music platform: the old streaming engine is gone, and
nothing here knows about Qobuz, Tidal or Deezer.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import httpx


@dataclass(frozen=True, slots=True)
class ByteResponse:
    status: int
    length: int | None
    chunks: Iterator[bytes]
    _closer: Callable[[], None] | None = field(
        default=None, repr=False, compare=False
    )

    def close(self) -> None:
        """Release the response and any underlying connection/stream."""
        close_chunks = getattr(self.chunks, "close", None)
        if close_chunks is not None:
            close_chunks()
        if self._closer is not None:
            self._closer()

    def __enter__(self) -> "ByteResponse":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self.close()
        return False


class ByteSource(ABC):
    @abstractmethod
    def stream(self, url: str, start: int) -> ByteResponse: ...


class HttpByteSource(ByteSource):
    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(follow_redirects=True)
        self._owns_client = client is None
        self._closed = False

    def stream(self, url: str, start: int) -> ByteResponse:
        if self._closed:
            raise RuntimeError("HttpByteSource is closed")
        headers = {"Range": f"bytes={start}-"} if start else {}
        response = self._client.send(
            self._client.build_request("GET", url, headers=headers), stream=True
        )
        length_header = response.headers.get("content-length")
        try:
            length = int(length_header) if length_header is not None else None
        except ValueError:
            length = None
        if not 200 <= response.status_code < 300:
            # Close the failed response immediately so a caller that only
            # inspects status cannot leak the connection.
            status = response.status_code
            response.close()
            return ByteResponse(
                status=status,
                length=length,
                chunks=iter(()),
            )
        return ByteResponse(
            status=response.status_code,
            length=length,
            chunks=self._chunks(response),
            _closer=response.close,
        )

    @staticmethod
    def _chunks(response: httpx.Response) -> Iterator[bytes]:
        try:
            yield from response.iter_bytes()
        finally:
            response.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "HttpByteSource":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self.close()
        return False
