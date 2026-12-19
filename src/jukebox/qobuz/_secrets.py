import base64
import re
from urllib.parse import urljoin, urlsplit

import httpx

#: The public catalogue page and its script bundle must stay on this origin;
#: a cross-origin script URL or redirect would escape the trust boundary.
_OPEN_HOST = "open.qobuz.com"
_OPEN_ORIGIN = f"https://{_OPEN_HOST}"
_MAX_BUNDLE_REDIRECTS = 5

_BUNDLE_RE = re.compile(
    r'<script src="(/resources/\d+\.\d+\.\d+-[a-z]\d{3}/bundle\.js)"></script>'
)
_APP_ID_RE = re.compile(
    r'production:{api:{appId:"(?P<app_id>\d{9})",appSecret:"(?P<app_secret>\w{32})'
)
_SEED_RE = re.compile(
    r'[a-z]\.initialSeed\("(?P<seed>[\w=]+)",window\.utimezone\.(?P<timezone>[a-z]+)\)'
)
_INFO_TEMPLATE = (
    r'name:"\w+/(?P<timezone>{timezones})",info:"(?P<info>[\w=]+)",extras:"(?P<extras>[\w=]+)"'
)

# open.qobuz.com is the public catalogue player.  Its main.js carries the
# app id that the catalogue endpoints answer anonymously; unlike the
# signed-in web player's bundle, no account token is involved.
_OPEN_SCRIPT_RE = re.compile(
    r'<script[^>]+src="(?P<script>[^"]+/js/main\.js)"'
)
_OPEN_API_RE = re.compile(
    r'qobuzapi\s*=\s*\{app_id:"(?P<app_id>\d{6,12})"'
    r'(?:,app_secret:"(?P<app_secret>[a-f0-9]{32})")?'
)
# A public/anonymous token may be embedded in either bundle.  Only named
# fields are accepted so an unrelated `token:` in minified code cannot be
# mistaken for a credential.
_TOKEN_RE = re.compile(
    r'(?:user_auth_token|anonymous_token|public_token)\s*[:=]\s*'
    r'"(?P<token>[^"]{8,})"'
)


def _parse_web_bundle(bundle: str) -> tuple[str, list[str]]:
    app_id_match = _APP_ID_RE.search(bundle)
    if app_id_match is None:
        raise RuntimeError("could not find app_id in bundle")
    app_id = app_id_match.group("app_id")

    seeds: dict[str, list[str]] = {}
    for match in _SEED_RE.finditer(bundle):
        seeds[match.group("timezone")] = [match.group("seed")]
    keys = list(seeds)
    if len(keys) >= 2:
        second = seeds.pop(keys[1])
        seeds = {keys[1]: second, **seeds}

    info_re = _INFO_TEMPLATE.format(
        timezones="|".join(tz.capitalize() for tz in seeds)
    )
    for match in re.finditer(info_re, bundle):
        timezone, info, extras = match.group("timezone", "info", "extras")
        seeds.setdefault(timezone.lower(), []).extend([info, extras])

    secrets: list[str] = []
    for parts in seeds.values():
        raw = "".join(parts)[:-44]
        try:
            secret = base64.standard_b64decode(raw).decode("utf-8")
        except Exception:
            continue
        if secret:
            secrets.append(secret)
    literal = app_id_match.group("app_secret")
    if literal and literal not in secrets:
        secrets.append(literal)
    if not secrets:
        raise RuntimeError("no app secrets found in bundle")
    return app_id, secrets


def fetch_app_credentials(
    client: httpx.Client | None = None,
) -> tuple[str, list[str]]:
    """Scrape the signed-in web player bundle for app id and secrets.

    The optional client lets offline tests serve the bundle from a mock
    transport.  The caller owns a supplied client.
    """
    owned = client is None
    client = client or httpx.Client(follow_redirects=True)
    try:
        login_page = client.get("https://play.qobuz.com/login").text
        bundle_match = _BUNDLE_RE.search(login_page)
        if bundle_match is None:
            raise RuntimeError("could not find bundle.js on play.qobuz.com/login")
        bundle = client.get(
            "https://play.qobuz.com" + bundle_match.group(1)
        ).text
    finally:
        if owned:
            client.close()

    return _parse_web_bundle(bundle)


def _validate_bundle_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != _OPEN_HOST
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
    ):
        raise RuntimeError(
            f"refusing Qobuz bundle URL outside {_OPEN_ORIGIN}: {url}"
        )
    return url


def _fetch_bundle(client: httpx.Client, bundle_url: str) -> httpx.Response:
    current = _validate_bundle_url(bundle_url)
    for _ in range(_MAX_BUNDLE_REDIRECTS + 1):
        response = client.get(current, follow_redirects=False)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if not location:
                response.raise_for_status()
                raise RuntimeError("Qobuz bundle redirect has no Location")
            current = _validate_bundle_url(urljoin(current, location))
            continue
        response.raise_for_status()
        return response
    raise RuntimeError("too many redirects while fetching Qobuz bundle")


def fetch_public_credentials(
    client: httpx.Client | None = None,
) -> tuple[str, str, str]:
    """Discover the public catalogue app id, secret and any embedded token.

    ``open.qobuz.com`` is the anonymous catalogue surface.  Its app id is
    the one that answers ``track/get``, ``album/get``, ``artist/get`` and
    ``playlist/get`` without an account.  The token is normally empty:
    Qobuz serves those endpoints app-id-only.  It is still parsed when a
    bundle carries a named anonymous/public token, so a region that starts
    requiring one keeps working without a code change.
    """
    owned = client is None
    client = client or httpx.Client(follow_redirects=True)
    try:
        page = client.get(f"{_OPEN_ORIGIN}/")
        page.raise_for_status()
        script_match = _OPEN_SCRIPT_RE.search(page.text)
        if script_match is None:
            raise RuntimeError(
                "could not find main.js on open.qobuz.com"
            )
        bundle_url = _validate_bundle_url(
            urljoin(f"{_OPEN_ORIGIN}/", script_match.group("script"))
        )
        response = _fetch_bundle(client, bundle_url)
        bundle = response.text
    finally:
        if owned:
            client.close()

    app_match = _OPEN_API_RE.search(bundle)
    if app_match is None:
        raise RuntimeError("could not find app_id in open.qobuz.com bundle")
    token_match = _TOKEN_RE.search(bundle)
    return (
        app_match.group("app_id"),
        app_match.group("app_secret") or "",
        token_match.group("token") if token_match else "",
    )
