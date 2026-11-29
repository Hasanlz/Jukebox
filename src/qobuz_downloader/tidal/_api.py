"""Public Tidal partner-API constants and tiny response helpers.

The partner token is the one Tidal's embed player uses.  It reads catalog
metadata without a user login, so the intake adapter needs nothing else from
this package.  Streaming still lives in :mod:`qobuz_downloader.tidal.live`
and keeps its device login.
"""

from __future__ import annotations

import re
from typing import Any

API_BASE = "https://api.tidal.com/v1/"
# public partner token from Tidal's embed player: search/metadata only
PARTNER_TOKEN = "TPIsV0A9lyiqKl9u"
IMAGE_BASE = "https://resources.tidal.com/images"

_YEAR = re.compile(r"\s*(\d{4})")


def cover_url(cover: Any) -> str | None:
    """Turn a Tidal cover uuid into an image URL, or pass a URL through."""
    if cover is None:
        return None
    value = str(cover).strip()
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return value
    return f"{IMAGE_BASE}/{value.replace('-', '/')}/orig.jpg"


def release_year(value: Any) -> int | None:
    """Extract the year from Tidal's ``releaseDate`` (``YYYY-MM-DD``)."""
    if value is None:
        return None
    match = _YEAR.match(str(value))
    return int(match.group(1)) if match else None
