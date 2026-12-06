"""Offline settings migration and service-probe tests."""

from __future__ import annotations

import json
import stat

import pytest

from quaver import login
from quaver.settings import Settings, indexer_categories, load, save


def test_old_qobuz_settings_load_and_unknown_fields_are_ignored(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "download_dir": str(tmp_path / "music"),
                "quality": "cd",
                "dir_template": "{artist}/{album}",
                "file_template": "{tracknumber} - {title}",
                "lyrics": False,
                "remember": True,
                "email": "old@example.com",
                "password": "secret",
                "token": "token",
                "app_id": "app",
                "app_secret": "appsecret",
                "unknown_future_key": [1, 2, 3],
            }
        )
    )

    settings = load(path)

    assert settings.download_dir == str(tmp_path / "music")
    assert settings.quality == "cd"
    assert settings.lyrics is False
    # Removed credential fields are not turned into attributes.
    for removed in ("email", "password", "token", "app_id", "app_secret", "remember"):
        assert not hasattr(settings, removed)
    assert settings.indexer_url == ""
    assert settings.min_seeders == 1
    assert settings.keep_torrents is False


def test_new_service_settings_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    settings = Settings(
        download_dir=str(tmp_path / "library"),
        quality="hires96",
        indexer_url="http://prowlarr:9696/1/api",
        indexer_api_key="key",
        indexer_categories="3000,3010",
        qbittorrent_url="http://qbit:8080",
        qbittorrent_username="user",
        qbittorrent_password="pw",
        qbittorrent_category="music",
        qbittorrent_save_path=str(tmp_path / "torrents"),
        metadata_platform="tidal",
        min_seeders=3,
        limit=2,
        keep_torrents=True,
        allow_lossy=True,
    )

    save(settings, path)
    loaded = load(path)

    assert loaded == settings
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert indexer_categories(loaded) == ("3000", "3010")


def test_empty_categories_fall_back_to_defaults():
    assert indexer_categories(Settings(indexer_categories=" , ")) == (
        "3000",
        "3010",
        "3040",
    )


def test_download_timeouts_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    settings = Settings(
        qbittorrent_stall_timeout=90,
        qbittorrent_completion_timeout=7200,
    )

    save(settings, path)
    loaded = load(path)

    assert loaded.qbittorrent_stall_timeout == 90
    assert loaded.qbittorrent_completion_timeout == 7200
    assert Settings().qbittorrent_stall_timeout == 300
    assert Settings().qbittorrent_completion_timeout == 3600


def test_invalid_download_timeouts_fall_back_safely(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "qbittorrent_stall_timeout": -5,
                "qbittorrent_completion_timeout": 0,
            }
        )
    )

    settings = load(path)

    assert settings.qbittorrent_stall_timeout == 0
    assert settings.qbittorrent_completion_timeout == 3600


def test_build_client_passes_download_timeouts():
    client = login.build_client(
        Settings(
            qbittorrent_url="http://qbit:8080",
            qbittorrent_username="admin",
            qbittorrent_password="secret",
            qbittorrent_stall_timeout=0,
            qbittorrent_completion_timeout=7200,
        )
    )
    try:
        assert client._config.stall_timeout is None
        assert client._config.completion_timeout == 7200
    finally:
        client.close()


def test_wrong_typed_old_values_are_ignored(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "download_dir": 42,
                "lyrics": "yes",
                "min_seeders": True,
                "indexer_timeout": "not-a-number",
            }
        )
    )

    settings = load(path)

    assert settings.download_dir == Settings().download_dir
    assert settings.lyrics is True
    assert settings.min_seeders == 1
    assert settings.indexer_timeout == 30.0


def test_malformed_settings_file_does_not_crash(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ not json")
    assert load(path) == Settings()


def test_indexer_probe_requires_url_and_key():
    with pytest.raises(ValueError, match="Torznab URL"):
        login.test_indexer(Settings())
    with pytest.raises(ValueError, match="API key"):
        login.test_indexer(Settings(indexer_url="http://x/api"))


def test_qbittorrent_probe_requires_credentials():
    with pytest.raises(ValueError, match="qBittorrent URL"):
        login.test_qbittorrent(Settings())
    with pytest.raises(ValueError, match="username and password"):
        login.test_qbittorrent(Settings(qbittorrent_url="http://qbit:8080"))
