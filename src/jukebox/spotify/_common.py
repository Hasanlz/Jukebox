"""HTTP retry and pagination helpers shared by the Spotify backends.

Spotify rate-limits hard and occasionally returns a transient 5xx.  A metadata
run must not drop a track because one request was throttled, so requests are
retried with a small exponential backoff.  ``Retry-After`` wins when present,
capped so one stale header cannot stall a thousand-track playlist.

The sleep callable is injectable; tests pass a no-op and assert it was called.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from jukebox.spotify._errors import SpotifyHTTPError

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS = 0.5
MAX_RETRY_AFTER = 10.0


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta)


def backoff_delay(
    attempt: int,
    retry_after: str | None = None,
    *,
    base: float = DEFAULT_BACKOFF_SECONDS,
) -> float:
    """Delay before attempt ``attempt + 1``."""
    delay = base * (2 ** max(0, attempt - 1))
    parsed = _retry_after_seconds(retry_after)
    if parsed is not None:
        delay = max(delay, min(parsed, MAX_RETRY_AFTER))
    return delay


class RetryingHTTP:
    """A tiny wrapper around an ``httpx.Client`` with Spotify's retry policy."""

    def __init__(
        self,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None] | None = None,
        attempts: int = DEFAULT_ATTEMPTS,
        backoff: float = DEFAULT_BACKOFF_SECONDS,
    ) -> None:
        self.http = http
        self._sleep = sleep
        self.attempts = max(1, attempts)
        self.backoff = backoff

    def _wait(self, seconds: float) -> None:
        # Resolve time.sleep at call time so a monkeypatched sleeper is
        # honoured even when the adapter was constructed earlier.
        (self._sleep or time.sleep)(seconds)

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        last_error: Exception | None = None
        last_status: int | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                response = self.http.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as error:
                last_error = error
            else:
                if response.status_code not in RETRYABLE_STATUS:
                    return response
                last_status = response.status_code
                last_error = SpotifyHTTPError(
                    f"HTTP {response.status_code}: {response.text.strip()[:200]}",
                    status=response.status_code,
                    url=url,
                )
                if attempt >= self.attempts:
                    return response
                self._wait(
                    backoff_delay(
                        attempt,
                        response.headers.get("Retry-After"),
                        base=self.backoff,
                    )
                )
                continue
            if attempt < self.attempts:
                self._wait(backoff_delay(attempt, base=self.backoff))
        raise SpotifyHTTPError(
            f"request failed after {self.attempts} attempt(s): {last_error}",
            status=last_status,
            url=url,
        )

    def get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
        response = self.request("GET", url, **kwargs)
        return json_object(response, url)


def json_object(response: httpx.Response, url: str) -> dict[str, Any]:
    if response.status_code >= 400:
        raise SpotifyHTTPError(
            f"HTTP {response.status_code} for {url}:"
            f" {response.text.strip()[:200]}",
            status=response.status_code,
            url=url,
        )
    try:
        payload = response.json()
    except ValueError as error:
        raise SpotifyHTTPError(f"invalid JSON from {url}", url=url) from error
    if not isinstance(payload, dict):
        raise SpotifyHTTPError(f"unexpected JSON from {url}", url=url)
    return payload


def page_url(
    url: str,
    payload: dict[str, Any],
    *,
    item_count: int,
    total: int | None,
    page_size: int,
) -> str | None:
    """Next page URL, honouring Spotify's ``next`` or a missing-total fallback.

    Real responses always carry ``next``; captured fixtures sometimes elide it
    and only provide ``total``.  Constructing the next offset there keeps the
    >100-track path working without inventing entries.
    """
    next_url = payload.get("next")
    if next_url:
        return str(next_url)
    if total is not None and item_count < total:
        parts = urlsplit(url)
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key not in ("limit", "offset")
        ]
        query.extend(
            [("limit", str(page_size)), ("offset", str(item_count))]
        )
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path,
                urlencode(query),
                parts.fragment,
            )
        )
    return None
