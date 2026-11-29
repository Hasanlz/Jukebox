"""Pagination for Deezer's public API.

The public API caps every collection at 25 items per page:

* an album or playlist embeds the first page as ``tracks: {data, total}``;
* a follow-up request returns a bare ``{data, total, next}`` page;
* an artist's albums are a bare ``{data, total, next}`` collection.

Both the streaming client and the metadata-only intake adapter need the same
rules, so they live here instead of being copied.  Fetching is injected as a
``(path, index) -> payload`` callable; this module never talks to the network
and knows nothing about credentials.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

PAGE_SIZE = 25

FetchPage = Callable[[str, int], Mapping[str, Any]]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _data(payload: Any) -> list[dict[str, Any]]:
    data = _mapping(payload).get("data")
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _total(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def page_items(
    fetch: FetchPage,
    path: str,
    *,
    start: int = 0,
    total: int | None = None,
) -> list[dict[str, Any]]:
    """Read every remaining page of a collection, starting at ``start``.

    ``total`` is the count the parent object already advertised; follow-up
    pages may repeat or refine it.  A page that returns no items always ends
    the loop, so a broken ``total`` can never spin forever.
    """
    items: list[dict[str, Any]] = []
    index = start
    while True:
        page = _mapping(fetch(path, index))
        batch = _data(page)
        if not batch:
            break
        items.extend(batch)
        index += len(batch)

        page_total = _total(page.get("total"))
        if page_total is not None:
            total = page_total
        if total is not None and index >= total:
            break
        if total is None and not page.get("next"):
            break
    return items


def edge_items(
    parent: Mapping[str, Any] | None,
    path: str,
    fetch: FetchPage,
    *,
    total_hint: int | None = None,
) -> list[dict[str, Any]]:
    """Every item of an album/playlist ``tracks`` edge, across pages.

    Accepts the three shapes the API returns: a parent with
    ``tracks: {data, total}``, a parent with a top-level ``data`` list, and
    a page payload with ``data``.  The first page is reused instead of being
    requested again.
    """
    payload = _mapping(parent)
    edge = payload.get("tracks")

    if isinstance(edge, Mapping):
        items = _data(edge)
        total = _total(edge.get("total")) or _total(payload.get("total"))
        has_next = bool(edge.get("next"))
    elif isinstance(edge, list):
        items = [item for item in edge if isinstance(item, dict)]
        total = _total(payload.get("total"))
        has_next = bool(payload.get("next"))
    else:
        items = _data(payload)
        total = _total(payload.get("total"))
        has_next = bool(payload.get("next"))

    if total is None:
        total = total_hint
    if total is not None and len(items) < total:
        items.extend(page_items(fetch, path, start=len(items), total=total))
    elif total is None and has_next:
        # No advertised count, but the API says more exist: let
        # ``page_items`` follow ``next`` until it stops.
        items.extend(page_items(fetch, path, start=len(items)))
    return items
