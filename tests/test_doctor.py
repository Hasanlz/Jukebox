"""Tests for the qBittorrent speed doctor (offline, no HTTP)."""

from __future__ import annotations

from jukebox.torrent import diagnose
from jukebox.torrent._doctor import Finding

CLEAN = {
    "dl_limit": 0,
    "alt_dl_limit": 8192,
    "scheduler_enabled": False,
    "schedule_from": 480,
    "schedule_to": 1200,
    "max_active_downloads": 5,
    "queueing_enabled": True,
    "dht": True,
    "pex": True,
    "lsd": True,
    "listen_port": 6881,
}


class StubClient:
    def __init__(self, preferences, transfer=None, error=None):
        self._preferences = preferences
        self.transfer = transfer or {"connection_status": "connected"}
        self.error = error

    def preferences(self):
        return self._preferences

    def transfer_info(self):
        if self.error is not None:
            raise self.error
        return self.transfer


def by_label(findings: list[Finding], label: str) -> Finding:
    return next(finding for finding in findings if finding.label == label)


def test_clean_settings_produce_only_ok_findings():
    findings = diagnose(StubClient(CLEAN), max_parallel=3)

    assert findings
    assert not [finding for finding in findings if finding.is_problem]
    assert by_label(findings, "global download limit").detail == "unlimited"
    assert by_label(findings, "listen port").detail == "reachable on port 6881"


def test_throttles_are_reported():
    preferences = {
        **CLEAN,
        "dl_limit": 1_048_576,
        "scheduler_enabled": True,
        "alt_dl_limit": 1024,
        "max_active_downloads": 2,
        "dht": False,
        "lsd": False,
    }
    findings = diagnose(
        StubClient(preferences, {"connection_status": "firewalled"}),
        max_parallel=4,
    )

    assert by_label(findings, "global download limit").status == "warn"
    assert "1 MiB/s" in by_label(findings, "global download limit").detail
    alternate = by_label(findings, "alternative speed limits")
    assert alternate.status == "warn"
    assert "08:00–20:00" in alternate.detail
    assert "1 KiB/s" in alternate.detail
    active = by_label(findings, "active downloads")
    assert active.status == "warn"
    assert "2" in active.detail and "4" in active.detail
    assert by_label(findings, "DHT").status == "warn"
    assert by_label(findings, "PeX").status == "ok"
    assert by_label(findings, "LSD").status == "warn"
    assert by_label(findings, "listen port").status == "warn"
    assert "firewalled" in by_label(findings, "listen port").detail


def test_queueing_disabled_means_no_active_download_cap():
    findings = diagnose(
        StubClient({**CLEAN, "queueing_enabled": False, "max_active_downloads": 1}),
        max_parallel=4,
    )

    active = by_label(findings, "active downloads")
    assert active.status == "ok"
    assert "unlimited" in active.detail


def test_unlimited_active_downloads_is_ok():
    findings = diagnose(
        StubClient({**CLEAN, "max_active_downloads": -1}),
        max_parallel=4,
    )
    assert by_label(findings, "active downloads").status == "ok"


def test_transfer_info_failure_is_a_warning_not_a_crash():
    findings = diagnose(StubClient(CLEAN, error=OSError("boom")), max_parallel=3)
    port = by_label(findings, "listen port")
    assert port.status == "warn"
    assert "OSError" in port.detail


def test_missing_peer_discovery_keys_are_not_reported_as_off():
    preferences = {key: value for key, value in CLEAN.items() if key != "pex"}
    findings = diagnose(StubClient(preferences), max_parallel=3)
    assert by_label(findings, "PeX").detail == "not reported"
