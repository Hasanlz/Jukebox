import httpx
import pytest

from jukebox.qobuz._secrets import fetch_public_credentials

BUNDLE = 'qobuzapi={app_id:"123456789"}'
SCRIPT_PAGE = '<script src="/resources/2.2.3/js/main.js"></script>'


def test_cross_origin_script_url_is_not_fetched():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "open.qobuz.com" and request.url.path == "/":
            return httpx.Response(
                200,
                text='<script src="https://evil.example/js/main.js"></script>',
            )
        return httpx.Response(200, text=BUNDLE)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )

    with pytest.raises(RuntimeError):
        fetch_public_credentials(client=client)
    assert calls == ["https://open.qobuz.com/"]


def test_cross_origin_redirect_on_bundle_is_not_followed():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/":
            return httpx.Response(200, text=SCRIPT_PAGE)
        if request.url.host == "open.qobuz.com" and request.url.path.endswith(
            "/js/main.js"
        ):
            return httpx.Response(
                302, headers={"Location": "https://evil.example/js/main.js"}
            )
        return httpx.Response(200, text=BUNDLE)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )

    with pytest.raises(RuntimeError):
        fetch_public_credentials(client=client)
    assert all("evil.example" not in url for url in calls)
    assert calls[0] == "https://open.qobuz.com/"
    assert len(calls) == 2


def test_same_origin_bundle_redirect_is_allowed():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/":
            return httpx.Response(200, text=SCRIPT_PAGE)
        if request.url.path == "/resources/2.2.3/js/main.js":
            return httpx.Response(
                302, headers={"Location": "/resources/3.0.0/js/main.js"}
            )
        if request.url.path == "/resources/3.0.0/js/main.js":
            return httpx.Response(200, text=BUNDLE)
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )

    app_id, secret, token = fetch_public_credentials(client=client)

    assert (app_id, secret, token) == ("123456789", "", "")
    assert calls[-1] == "https://open.qobuz.com/resources/3.0.0/js/main.js"
