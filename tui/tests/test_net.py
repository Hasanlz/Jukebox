"""Proxy env normalization (socks:// -> socks5://) and httpx compatibility."""

from __future__ import annotations

import httpx

from quaver.net import normalize_proxy_env


def test_socks_scheme_normalized(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "socks://127.0.0.1:1080")
    monkeypatch.setenv("https_proxy", "SOCKS://127.0.0.1:7890")
    changed = normalize_proxy_env()
    import os

    assert os.environ["ALL_PROXY"] == "socks5://127.0.0.1:1080"
    assert os.environ["https_proxy"] == "socks5://127.0.0.1:7890"
    assert set(changed) == {"ALL_PROXY", "https_proxy"}
    # httpx accepts clients once the scheme is fixed (this raised before)
    httpx.Client().close()


def test_other_schemes_untouched(monkeypatch):
    import os

    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("https_proxy", "socks5://127.0.0.1:1080")
    changed = normalize_proxy_env()
    assert changed == {}
    assert os.environ["ALL_PROXY"] == "http://127.0.0.1:8080"
    assert os.environ["https_proxy"] == "socks5://127.0.0.1:1080"
