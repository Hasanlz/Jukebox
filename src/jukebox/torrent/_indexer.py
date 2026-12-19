"""Torznab indexer client used by the torrent acquisition backend.

Prowlarr and Jackett both expose Torznab, one stable XML contract over many
trackers.  This module speaks that contract and nothing tracker-specific:

* ``LiveTorznab`` performs a search over ``httpx`` and returns canonical
  :class:`~jukebox.domain.Release` values.
* ``parse_torznab`` turns a Torznab RSS document into releases and is kept
  separate so the XML dialect can be tested without HTTP.

Two endpoint shapes are supported by passing the URL the aggregator documents:

* Prowlarr per-indexer: ``http://prowlarr:9696/<id>/api``
* Jackett all-indexers: ``http://jackett:9117/api/v2.0/indexers/all/results/torznab/api``

A single ``TORRENT_INDEXER_URL`` may name several endpoints, separated by
whitespace or semicolons.  Prowlarr exposes one endpoint per indexer rather
than an aggregate feed, so :class:`LiveTorznabPool` searches all of them and
merges the results (deduplicated by info hash).  Set the categories to the
union of the endpoints' music categories when they differ.

The API key is a request parameter, never part of the stored endpoint.  It is
also scrubbed from every URL and raw payload a release carries, so it cannot
leak into logs, exceptions or the queue.  Tracker ``passkey`` values are kept
in download URLs because qBittorrent needs them, but :func:`redact` hides them
from logs.
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from jukebox.domain import Release

log = logging.getLogger(__name__)

DEFAULT_CATEGORIES: tuple[str, ...] = ("3000", "3010", "3040")

#: Parameters that are always built by the client and must not be duplicated
#: when a user pastes a complete Torznab URL into the configuration.
_REQUEST_PARAMS = frozenset({"t", "q", "cat", "extended", "limit"})

_REDACTED = "[redacted]"
_SECRET_QUERY = re.compile(
    r"(?i)\b(apikey|api_key|passkey|pk)=([^&\s\"'<>]+)"
)
_HEX_HASH = re.compile(r"^[0-9a-fA-F]{40}$")
_BASE32_HASH = re.compile(r"^[A-Za-z2-7]{32}$")


class IndexerError(RuntimeError):
    """A Torznab search failed.

    ``retryable`` is true for transport failures and exhausted 429/5xx
    retries.  Authentication and malformed-document errors stop immediately.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@runtime_checkable
class TorznabIndexer(Protocol):
    """What the acquisition layer needs from an indexer."""

    def search(
        self,
        query: str,
        categories: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[Release]: ...


def redact(text: object, *secrets: str) -> str:
    """Return ``text`` with credentials removed.

    Every explicit secret is replaced, then any ``apikey``/``passkey``/``pk``
    query parameter is masked.  Callers should pass the indexer API key; the
    query-parameter pass protects credentials that arrived inside a tracker
    URL.
    """

    value = str(text)
    for secret in secrets:
        if not secret:
            continue
        value = value.replace(secret, _REDACTED)
        encoded = quote(secret, safe="")
        if encoded != secret:
            value = value.replace(encoded, _REDACTED)
    return _SECRET_QUERY.sub(lambda match: f"{match.group(1)}={_REDACTED}", value)


class LiveTorznab:
    """Search a Prowlarr or Jackett Torznab endpoint."""

    def __init__(
        self,
        url: str | None = None,
        api_key: str = "",
        *,
        base_url: str | None = None,
        categories: Sequence[str] = DEFAULT_CATEGORIES,
        limit: int = 100,
        timeout: float = 30.0,
        retries: int = 2,
        max_retry_delay: float = 60.0,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        endpoint = url or base_url
        if not endpoint:
            raise ValueError("a Torznab URL is required")
        cleaned_url, embedded_key = _clean_base_url(endpoint)
        self._url = cleaned_url
        self._api_key = api_key or embedded_key
        self._redaction_marker = _REDACTED
        self._categories = _category_sequence(categories)
        self._limit = limit
        self._retries = max(0, retries)
        self._max_retry_delay = max(0.0, max_retry_delay)
        self._sleep = sleep
        self._owns_http = http is None
        self._http = http or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "jukebox/0.3 "
                    "(https://github.com/Hasanlz/Jukebox)"
                )
            },
        )

    def search(
        self,
        query: str,
        categories: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[Release]:
        """Search the endpoint and return canonical, deduplicated releases.

        ``categories=None`` uses the configured music categories.  An empty
        sequence disables both the ``cat`` request parameter and client-side
        category filtering.
        """

        allowed = (
            _category_sequence(categories)
            if categories is not None
            else self._categories
        )
        effective_limit = self._limit if limit is None else limit
        params = self._params(query, allowed, effective_limit)

        log.debug(
            "torznab search q=%r categories=%s limit=%s",
            query,
            allowed,
            effective_limit,
        )

        target = _request_url(self._url, params)
        for attempt in range(self._retries + 1):
            try:
                response = self._http.get(target)
            except httpx.HTTPError as error:
                if attempt < self._retries:
                    delay = _backoff(attempt)
                    log.warning(
                        "torznab transport error, retrying in %.2fs (%d/%d)",
                        delay,
                        attempt + 1,
                        self._retries,
                    )
                    self._sleep(delay)
                    continue
                detail = redact(
                    f"{type(error).__name__}: {error}", self._api_key
                )
                raise IndexerError(
                    f"indexer error: {detail}", retryable=True
                ) from None

            status = response.status_code
            if status in (401, 403):
                raise IndexerError(
                    "indexer error: check TORRENT_INDEXER_API_KEY"
                ) from None

            if status == 429 or 500 <= status < 600:
                if attempt < self._retries:
                    delay = _retry_delay(
                        response, attempt, self._max_retry_delay
                    )
                    log.warning(
                        "torznab HTTP %d, retrying in %.2fs (%d/%d)",
                        status,
                        delay,
                        attempt + 1,
                        self._retries,
                    )
                    self._sleep(delay)
                    continue
                raise IndexerError(
                    f"indexer error: HTTP {status} after {attempt + 1} attempts",
                    retryable=True,
                ) from None

            if status >= 400:
                raise IndexerError(f"indexer error: HTTP {status}") from None

            releases = parse_torznab(
                response.content,
                api_key=self._api_key,
                redaction_marker=getattr(self, "_redaction_marker", _REDACTED),
            )
            filtered = [
                release
                for release in releases
                if _category_allowed(release.categories, allowed)
            ]
            deduplicated = _deduplicate(filtered)
            log.debug(
                "torznab search returned %d releases (%d before filtering)",
                len(deduplicated),
                len(releases),
            )
            return deduplicated

        # The loop always returns or raises; this is only for type checkers.
        raise AssertionError("unreachable")

    def caps(self) -> None:
        """Fetch the Torznab capabilities document to validate the endpoint.

        Used once at startup so a wrong URL or key fails with a clear message
        before any metadata URL is fetched.  The document itself is not needed;
        a successful, well-formed ``<caps>`` response is the check.
        """

        params = {"t": "caps"}
        if self._api_key:
            params["apikey"] = self._api_key
        target = _request_url(self._url, params)
        try:
            response = self._http.get(target)
        except httpx.HTTPError as error:
            detail = redact(f"{type(error).__name__}: {error}", self._api_key)
            raise IndexerError(
                f"indexer error: {detail}", retryable=True
            ) from None

        status = response.status_code
        if status in (401, 403):
            raise IndexerError(
                "indexer error: check TORRENT_INDEXER_API_KEY"
            ) from None
        if status >= 400:
            raise IndexerError(
                f"indexer error: HTTP {status} from the capabilities request",
                retryable=status == 429 or status >= 500,
            ) from None

        try:
            root = ET.fromstring(response.content)
        except ET.ParseError:
            raise IndexerError(
                "indexer error: malformed capabilities response: "
                f"{_excerpt(response.content, self._api_key)}"
            ) from None
        error_element = _find_first(root, "error")
        if error_element is not None:
            code = (error_element.get("code") or "").strip()
            if code in {"100", "101", "102"}:
                raise IndexerError(
                    "indexer error: check TORRENT_INDEXER_API_KEY"
                ) from None
            description = (
                error_element.get("description")
                or _text(error_element)
                or "unknown error"
            )
            raise IndexerError(
                f"indexer error: {redact(description, self._api_key)}"
            ) from None
        if _local(root.tag) != "caps":
            raise IndexerError(
                "indexer error: not a Torznab capabilities document: "
                f"{_excerpt(response.content, self._api_key)}"
            )

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def authenticated_url(self, url: str | None) -> str | None:
        """Put the API key back into a download URL redacted by this client.

        Releases never carry the configured key into the queue.  Prowlarr
        download URLs still need it, so the layer that hands a URL to
        qBittorrent can re-authenticate it here instead of persisting a
        secret.
        """

        if not url or not self._api_key:
            return url
        marker = getattr(self, "_redaction_marker", _REDACTED)
        if marker != _REDACTED:
            return url.replace(marker, self._api_key)
        return url.replace(_REDACTED, self._api_key)

    @property
    def label(self) -> str:
        """A safe name for logs: the cleaned endpoint, never the API key."""

        return self._url

    def __enter__(self) -> LiveTorznab:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _params(
        self, query: str, categories: Sequence[str], limit: int | None
    ) -> dict[str, str]:
        params = {"t": "search", "q": query, "extended": "1"}
        if categories:
            params["cat"] = ",".join(categories)
        if limit is not None:
            params["limit"] = str(limit)
        if self._api_key:
            params["apikey"] = self._api_key
        return params


class LiveTorznabPool:
    """Search several Torznab endpoints and merge their releases.

    Prowlarr exposes one Torznab endpoint per indexer; unlike Jackett it has
    no all-indexers feed.  The pool lets a single run cover every configured
    indexer instead of silently settling for whichever one the user picked.

    A transport or rate-limit failure on one endpoint does not hide results
    from the others.  The search only raises when *every* endpoint fails, so
    a single dead tracker cannot fail a whole acquisition.

    Cooling an endpoint down must not turn a track into a false "no release
    found": if the endpoints that are still live answer with nothing, the
    cooling ones are probed once for this query.  A rate-limited endpoint can
    hold the only copy of a release, while a timeout or a 429 often lifts long
    before the run is over.  Probing only on an otherwise-empty result keeps
    the cooldown from hammering a busy endpoint on every healthy query.
    """

    def __init__(
        self,
        indexers: Sequence[TorznabIndexer],
        *,
        cooldown: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._indexers = tuple(indexers)
        if not self._indexers:
            raise ValueError("at least one Torznab indexer is required")
        # Give each client a distinct redaction marker so a pooled release
        # URL remembers which endpoint's key it was redacted with; restoring
        # with another endpoint's key would leak one credential to another
        # site and fail authentication.
        for position, indexer in enumerate(self._indexers):
            if isinstance(indexer, LiveTorznab):
                indexer._redaction_marker = f"[redacted:{position}]"
        self._cooldown = max(0.0, cooldown)
        self._clock = clock
        # A rate-limited Prowlarr endpoint (429) used to sleep for up to 60 s
        # on every query, stalling the whole run.  A pool client therefore
        # fails fast and sits out a cooldown instead.
        self._down_until: dict[int, float] = {}

    def search(
        self,
        query: str,
        categories: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[Release]:
        now = self._clock()
        cooling = [
            index
            for index in range(len(self._indexers))
            if self._down_until.get(index, 0.0) > now
        ]
        active = [
            index
            for index in range(len(self._indexers))
            if index not in cooling
        ]
        if not active:
            # Every endpoint is cooling down.  Probe them once rather than
            # returning an empty page: the rate limit may already have lifted.
            active = list(range(len(self._indexers)))
            cooling = []

        merged: list[Release] = []
        errors: list[IndexerError] = []
        answered = 0
        for index in active:
            releases, error = self._ask(
                index, query, categories=categories, limit=limit, now=now
            )
            if error is not None:
                errors.append(error)
                continue
            answered += 1
            merged.extend(releases)

        if not merged and cooling:
            # The live endpoints may simply not index this release while a
            # cooling one does.  Ask the cooling endpoints *after* the live
            # ones come back empty, so a healthy search never pays for it.
            for index in cooling:
                releases, error = self._ask(
                    index, query, categories=categories, limit=limit, now=now
                )
                if error is not None:
                    errors.append(error)
                    continue
                answered += 1
                self._down_until.pop(index, None)
                merged.extend(releases)

        if answered == 0 and errors:
            raise errors[0]
        return _deduplicate(merged)

    def _ask(
        self,
        index: int,
        query: str,
        *,
        categories: Sequence[str] | None,
        limit: int | None,
        now: float,
    ) -> tuple[list[Release], IndexerError | None]:
        """Search one endpoint, cooling it down when it asks us to back off."""

        indexer = self._indexers[index]
        try:
            releases = indexer.search(
                query, categories=categories, limit=limit
            )
        except IndexerError as error:
            if error.retryable:
                self._down_until[index] = now + self._cooldown
            log.warning(
                "torznab endpoint %s failed, continuing with the rest: %s",
                _endpoint_label(indexer),
                error,
            )
            return [], error
        return releases, None

    def caps(self) -> None:
        """Validate every endpoint; fail only when none is usable."""

        errors: list[IndexerError] = []
        checked = 0
        for indexer in self._indexers:
            caps = getattr(indexer, "caps", None)
            if caps is None:
                continue
            checked += 1
            try:
                caps()
            except IndexerError as error:
                errors.append(error)
                log.warning("torznab capabilities check failed: %s", error)
        if checked and len(errors) == checked:
            raise errors[0]

    def authenticated_url(self, url: str | None) -> str | None:
        """Restore the API key in a redacted download URL.

        Endpoints may be configured with distinct API keys.  Search results
        carry a per-endpoint marker so the original key can be restored even
        when the download host differs from the Torznab endpoint.  A URL that
        still uses the generic ``[redacted]`` marker is matched to its
        endpoint by origin/path; an ambiguous URL with distinct keys is left
        untouched rather than leaking one endpoint's key to another.
        """

        if not url:
            return url
        for indexer in self._indexers:
            marker = getattr(indexer, "_redaction_marker", _REDACTED)
            if marker != _REDACTED and marker in url:
                restore = getattr(indexer, "authenticated_url", None)
                if restore is not None:
                    restored = restore(url)
                    if restored != url:
                        return restored
                key = getattr(indexer, "_api_key", "")
                if key:
                    return url.replace(marker, key)
        matched = _matching_endpoint_indexer(self._indexers, url)
        if matched is not None:
            key = getattr(matched, "_api_key", "")
            if key:
                return url.replace(_REDACTED, key)
            restore = getattr(matched, "authenticated_url", None)
            return restore(url) if restore is not None else url
        keys = {
            key
            for indexer in self._indexers
            if (key := getattr(indexer, "_api_key", ""))
        }
        if len(keys) == 1:
            return url.replace(_REDACTED, next(iter(keys)))
        if keys:
            return url
        for indexer in self._indexers:
            restore = getattr(indexer, "authenticated_url", None)
            if restore is None:
                continue
            restored = restore(url)
            if restored != url:
                return restored
        return url

    def close(self) -> None:
        for indexer in self._indexers:
            close = getattr(indexer, "close", None)
            if close is not None:
                close()

    def __enter__(self) -> LiveTorznabPool:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _matching_endpoint_indexer(
    indexers: Sequence[TorznabIndexer], url: str
) -> TorznabIndexer | None:
    try:
        target = urlsplit(url)
    except ValueError:
        return None
    best_length = -1
    tied: list[TorznabIndexer] = []
    for indexer in indexers:
        endpoint = getattr(indexer, "_url", None)
        if not endpoint:
            continue
        try:
            base = urlsplit(endpoint)
        except ValueError:
            continue
        if target.scheme.casefold() != base.scheme.casefold():
            continue
        if target.netloc.casefold() != base.netloc.casefold():
            continue
        base_path = base.path.rstrip("/")
        target_path = target.path.rstrip("/")
        if base_path and not (
            target_path == base_path or target_path.startswith(base_path + "/")
        ):
            continue
        length = len(base_path)
        if length > best_length:
            best_length = length
            tied = [indexer]
        elif length == best_length:
            tied.append(indexer)
    if not tied:
        return None
    keys = {getattr(indexer, "_api_key", "") for indexer in tied}
    return tied[0] if len(keys) == 1 else None


def _endpoint_label(indexer: TorznabIndexer) -> str:
    label = getattr(indexer, "label", None)
    return str(label) if label else type(indexer).__name__


_URL_SEPARATOR = re.compile(r"[\s;]+")


def split_indexer_urls(value: str | None) -> tuple[str, ...]:
    """Split a configured endpoint list without touching URL query params.

    Newlines (the natural shape in a shell credentials file) and semicolons
    separate endpoints.  Commas are deliberately *not* separators: a pasted
    Torznab URL can carry ``cat=3000,3010`` and must stay one URL.
    """

    if not value:
        return ()
    return tuple(part for part in _URL_SEPARATOR.split(value.strip()) if part)


def torznab_from_url(
    url: str | None,
    api_key: str = "",
    *,
    categories: Sequence[str] = DEFAULT_CATEGORIES,
    limit: int = 100,
    timeout: float = 30.0,
    retries: int = 2,
) -> TorznabIndexer:
    """Build one client for a single URL, or a pool for a list.

    The return value only promises the :class:`TorznabIndexer` protocol, so
    callers do not branch on the endpoint count.
    """

    endpoints = split_indexer_urls(url)
    if not endpoints:
        raise ValueError("a Torznab URL is required")
    # The pool owns retry policy.  A pool client gets exactly one quick
    # retry for a transport blip or 5xx; a 429 then cools the endpoint down
    # instead of sleeping for a minute on every query and stalling the
    # healthy endpoints.
    if len(endpoints) == 1:
        return LiveTorznab(
            endpoints[0],
            api_key,
            categories=categories,
            limit=limit,
            timeout=timeout,
            retries=retries,
        )
    clients = [
        LiveTorznab(
            endpoint,
            api_key,
            categories=categories,
            limit=limit,
            timeout=timeout,
            retries=1,
            max_retry_delay=2.0,
        )
        for endpoint in endpoints
    ]
    return LiveTorznabPool(clients)


def parse_torznab(
    payload: bytes | str,
    *,
    api_key: str = "",
    redaction_marker: str = _REDACTED,
) -> list[Release]:
    """Parse a Torznab RSS document into canonical releases.

    Raises :class:`IndexerError` for malformed XML, a non-RSS document, or a
    Torznab ``<error>`` element.  An empty RSS feed is a valid empty result.
    """

    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise IndexerError(
            "indexer error: malformed XML response: "
            f"{_excerpt(raw, api_key)}"
        ) from None

    error_element = _find_first(root, "error")
    if error_element is not None:
        code = (error_element.get("code") or "").strip()
        description = (
            error_element.get("description")
            or _text(error_element)
            or "unknown error"
        )
        if code in {"100", "101", "102"}:
            raise IndexerError(
                "indexer error: check TORRENT_INDEXER_API_KEY"
            ) from None
        raise IndexerError(
            f"indexer error: {redact(description, api_key)}"
        ) from None

    if _local(root.tag) != "rss":
        raise IndexerError(
            "indexer error: not a Torznab RSS feed: "
            f"{_excerpt(raw, api_key)}"
        ) from None

    channel = _find_first(root, "channel")
    channel_indexer = _text(_child(channel, "title")) if channel is not None else None

    releases: list[Release] = []
    for item in root.iter():
        if _local(item.tag) != "item":
            continue
        release = _release_from_item(
            item, channel_indexer, api_key, redaction_marker
        )
        if release is not None:
            releases.append(release)
    return releases


def _release_from_item(
    item: ET.Element,
    channel_indexer: str | None,
    api_key: str,
    redaction_marker: str = _REDACTED,
) -> Release | None:
    title = _text(_child(item, "title"))
    if not title:
        return None

    attributes: dict[str, list[str]] = {}
    raw_categories: list[str] = []
    for child in item.iter():
        name = _local(child.tag)
        if name == "category":
            value = _text(child)
            if value:
                raw_categories.extend(_category_values(value))
        elif name == "attr":
            attribute_name = (child.get("name") or "").strip().casefold()
            attribute_value = (child.get("value") or "").strip()
            if not attribute_name:
                continue
            attributes.setdefault(attribute_name, []).append(attribute_value)
            if attribute_name == "category" and attribute_value:
                raw_categories.extend(_category_values(attribute_value))

    enclosure = _child(item, "enclosure")
    enclosure_url = _attribute(enclosure, "url")
    enclosure_length = _attribute(enclosure, "length")
    link = _text(_child(item, "link"))
    guid = _text(_child(item, "guid"))
    publish_date = _text(_child(item, "pubDate"))
    size_element = _text(_child(item, "size"))

    indexer = (
        _text(_child(item, "jackettindexer", "prowlarrindexer"))
        or _attribute(attributes, "indexer")
        or channel_indexer
    )

    magnet_url = _attribute(attributes, "magneturl", "magnet")
    if not magnet_url and _is_magnet(link):
        magnet_url = link
    if not magnet_url and _is_magnet(enclosure_url):
        magnet_url = enclosure_url

    torrent_url: str | None = None
    if enclosure_url and not _is_magnet(enclosure_url):
        torrent_url = enclosure_url
    elif link and not _is_magnet(link):
        torrent_url = link

    info_hash = _normalise_info_hash(
        _attribute(attributes, "infohash", "info_hash")
    )
    if info_hash is None:
        info_hash = _info_hash_from_magnet(magnet_url)

    size = (
        _as_int(_attribute(attributes, "size"))
        if _attribute(attributes, "size") is not None
        else None
    )
    if size is None:
        size = _as_int(size_element)
    if size is None:
        size = _as_int(enclosure_length)

    seeders = _as_int(_attribute(attributes, "seeders"))
    peers = _as_int(_attribute(attributes, "peers", "leechers"))

    numeric_categories = [
        value for value in raw_categories if value.strip().isdigit()
    ]
    categories = tuple(
        _hide_secret(value, api_key, redaction_marker) or value
        for value in dict.fromkeys(numeric_categories or raw_categories)
    )

    raw_payload = _sanitize_payload(
        {
            "title": title,
            "guid": guid,
            "link": link,
            "pubDate": publish_date,
            "size": size_element,
            "enclosure": {
                "url": enclosure_url,
                "length": enclosure_length,
                "type": _attribute(enclosure, "type"),
            },
            "categories": list(raw_categories),
            "attributes": attributes,
            "indexer": indexer,
        },
        api_key,
        redaction_marker,
    )

    return Release(
        title=_hide_secret(title, api_key, redaction_marker) or title,
        indexer=_hide_secret(indexer, api_key, redaction_marker),
        guid=_hide_secret(guid, api_key, redaction_marker),
        info_hash=info_hash,
        magnet_url=_hide_secret(magnet_url, api_key, redaction_marker),
        torrent_url=_hide_secret(torrent_url, api_key, redaction_marker),
        size=size,
        seeders=seeders,
        peers=peers,
        categories=categories,
        publish_date=_hide_secret(publish_date, api_key, redaction_marker),
        quality=None,
        # Release.parsed is the only free-form slot on the domain object; the
        # untouched Torznab item is kept there for diagnostics.  The release
        # parser owns the quality/name fields in ticket 08.
        parsed={"raw": raw_payload},
    )


def _request_url(base: str, params: dict[str, str]) -> httpx.URL:
    """Merge search parameters with any non-request query already in the URL."""
    parsed = httpx.URL(base)
    merged = [*parsed.params.multi_items(), *params.items()]
    return parsed.copy_with(params=merged)


def _clean_base_url(url: str) -> tuple[str, str]:
    """Strip search/API-key parameters from a pasted endpoint URL.

    Returns the cleaned URL and any embedded API key so it can be sent as a
    single ``apikey`` parameter.  This makes both documented endpoint shapes
    work whether the user includes the key in the URL or passes it separately.
    """

    parsed = httpx.URL(url)
    embedded_key = ""
    kept: list[tuple[str, str]] = []
    for key, value in parsed.params.multi_items():
        lowered = key.casefold()
        if lowered in {"apikey", "api_key"}:
            if not embedded_key:
                embedded_key = value
            continue
        if lowered in _REQUEST_PARAMS:
            continue
        kept.append((key, value))
    return str(parsed.copy_with(params=kept)), embedded_key


def _category_sequence(value: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    return tuple(str(part) for part in value)


def _category_values(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _category_allowed(
    categories: Iterable[str], allowed: Sequence[str]
) -> bool:
    if not allowed:
        return True
    codes = _category_codes(categories)
    if not codes:
        # No usable category information: do not drop a release on a guess.
        return True
    return any(code in allowed for code in codes)


def _category_codes(categories: Iterable[str]) -> set[str]:
    codes: set[str] = set()
    for raw in categories:
        value = str(raw).strip()
        if not value:
            continue
        if value.isdigit():
            codes.add(value)
            continue
        text = value.casefold()
        if "lossless" in text or "flac" in text:
            codes.update(("3000", "3040"))
        elif "mp3" in text:
            codes.update(("3000", "3010"))
        elif "audiobook" in text:
            codes.add("3030")
        elif any(word in text for word in ("movie", "film", "video", "tv", "series")):
            codes.add("2000")
        elif "game" in text:
            codes.add("1000")
        elif any(word in text for word in ("software", "application")):
            codes.add("4000")
        elif "book" in text:
            codes.add("7000")
        elif "audio" in text or "music" in text:
            codes.add("3000")
    return codes


def _deduplicate(releases: Iterable[Release]) -> list[Release]:
    """Collapse releases sharing an info hash, keeping the best entry.

    A magnet wins over a bare ``.torrent`` URL; then the healthier torrent
    wins.  Entries without a hash cannot be proven identical and are kept.
    """

    result: list[Release] = []
    index_by_hash: dict[str, int] = {}
    for release in releases:
        if not release.info_hash:
            result.append(release)
            continue
        existing_index = index_by_hash.get(release.info_hash)
        if existing_index is None:
            index_by_hash[release.info_hash] = len(result)
            result.append(release)
            continue
        if _preferred(release, result[existing_index]):
            result[existing_index] = release
    return result


def _preferred(candidate: Release, existing: Release) -> bool:
    candidate_magnet = bool(candidate.magnet_url)
    existing_magnet = bool(existing.magnet_url)
    if candidate_magnet != existing_magnet:
        return candidate_magnet
    return _health(candidate) > _health(existing)


def _health(release: Release) -> tuple[int, int]:
    # Unknown health is a sentinel, never zero: an unmeasured torrent must not
    # look like a dead one.  For choosing between duplicates the known value
    # still wins, which is the least surprising tie-break.
    seeders = release.seeders if release.seeders is not None else -1
    peers = release.peers if release.peers is not None else -1
    return seeders, peers


def _normalise_info_hash(value: str | None) -> str | None:
    if not value:
        return None
    token = value.strip()
    if token.casefold().startswith("urn:btih:"):
        token = token.split(":", 2)[2]
    token = token.split("&", 1)[0].strip()
    if not token:
        return None
    if _HEX_HASH.fullmatch(token):
        return token.casefold()
    if _BASE32_HASH.fullmatch(token):
        try:
            decoded = base64.b32decode(token.upper())
        except (binascii.Error, ValueError):
            return None
        if len(decoded) == 20:
            return decoded.hex()
    return None


def _info_hash_from_magnet(url: str | None) -> str | None:
    if not url or not _is_magnet(url):
        return None
    query = urlsplit(url).query
    for value in parse_qs(query, keep_blank_values=True).get("xt", []):
        if value.casefold().startswith("urn:btih:"):
            return _normalise_info_hash(value.split(":", 2)[2])
    match = re.search(r"(?i)urn:btih:([0-9a-z]+)", url)
    return _normalise_info_hash(match.group(1)) if match else None


def _is_magnet(value: str | None) -> bool:
    return bool(value) and value.strip().casefold().startswith("magnet:")


def _as_int(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip().replace(",", "")
    if not text:
        return None
    try:
        number = int(text)
    except ValueError:
        try:
            number = int(float(text))
        except (ValueError, OverflowError):
            return None
    # Torznab uses negative values for "unknown"; do not turn them into zero.
    return number if number >= 0 else None


def _attribute(
    element: ET.Element | dict[str, list[str]] | None, *names: str
) -> str | None:
    if element is None:
        return None
    if isinstance(element, dict):
        for name in names:
            values = element.get(name)
            if values:
                for value in reversed(values):
                    if value:
                        return value
        return None
    for name in names:
        value = element.get(name)
        if value:
            return value.strip() or None
    return None


def _child(element: ET.Element | None, *names: str) -> ET.Element | None:
    if element is None:
        return None
    wanted = {name.casefold() for name in names}
    for child in element:
        if _local(child.tag) in wanted:
            return child
    return None


def _find_first(root: ET.Element, name: str) -> ET.Element | None:
    wanted = name.casefold()
    for element in root.iter():
        if _local(element.tag) == wanted:
            return element
    return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def _text(element: ET.Element | None) -> str | None:
    if element is None:
        return None
    value = (element.text or "").strip()
    return value or None


def _hide_secret(
    value: str | None, secret: str, marker: str = _REDACTED
) -> str | None:
    if not value or not secret:
        return value
    hidden = value.replace(secret, marker)
    encoded = quote(secret, safe="")
    if encoded != secret:
        hidden = hidden.replace(encoded, marker)
    return hidden


def _sanitize_payload(
    value: Any, secret: str, marker: str = _REDACTED
) -> Any:
    if isinstance(value, str):
        return _hide_secret(value, secret, marker)
    if isinstance(value, list):
        return [_sanitize_payload(item, secret, marker) for item in value]
    if isinstance(value, dict):
        return {
            key: _sanitize_payload(item, secret, marker)
            for key, item in value.items()
        }
    return value


def _excerpt(payload: bytes, api_key: str) -> str:
    text = payload.decode("utf-8", errors="replace")
    text = " ".join(text.split())
    if not text:
        return "(empty body)"
    if len(text) > 200:
        text = text[:200] + "…"
    return redact(text, api_key)


def _backoff(attempt: int) -> float:
    return min(0.5 * (2**attempt), 8.0)


def _retry_delay(
    response: httpx.Response, attempt: int, max_delay: float = 60.0
) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), max_delay)
        except ValueError:
            pass
    return min(_backoff(attempt), max_delay)
