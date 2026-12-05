"""Diagnose the qBittorrent settings that cap download throughput.

Jukebox cannot make a single swarm faster: the transfer is qBittorrent's, and
the knobs that cap it live in qBittorrent's preferences.  This module turns the
ones that matter into a short, readable report so a slow run can be explained
instead of guessed at.

The report deliberately reads only known-safe preference keys.  The raw
payload can contain proxy credentials and must never be printed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass(frozen=True, slots=True)
class Finding:
    """One check result, rendered as ``STATUS  label: detail``."""

    status: str
    label: str
    detail: str

    @property
    def is_problem(self) -> bool:
        return self.status in {WARN, FAIL}


def diagnose(client: Any, *, max_parallel: int = 3) -> list[Finding]:
    """Return findings for the qBittorrent settings that limit speed.

    ``client`` only needs ``preferences()`` and ``transfer_info()``; the
    concrete :class:`QBittorrentClient` provides both.
    """

    preferences = _mapping(client.preferences())
    findings: list[Finding] = [
        _download_limit(preferences),
        _alternative_limits(preferences),
        _active_downloads(preferences, max_parallel=max_parallel),
        _peer_discovery(preferences, "dht", "DHT"),
        _peer_discovery(preferences, "pex", "PeX"),
        _peer_discovery(preferences, "lsd", "LSD"),
    ]

    try:
        transfer = _mapping(client.transfer_info())
    except Exception as error:  # noqa: BLE001 - one failed check is not fatal
        findings.append(
            Finding(
                WARN,
                "listen port",
                f"could not read transfer info ({type(error).__name__})",
            )
        )
    else:
        findings.append(_connection(transfer, preferences))
    return findings


def _download_limit(preferences: Mapping[str, object]) -> Finding:
    limit = _number(preferences.get("dl_limit"))
    if limit is not None and limit > 0:
        return Finding(
            WARN,
            "global download limit",
            f"{_rate(limit)} — remove the limit in qBittorrent's speed settings",
        )
    return Finding(OK, "global download limit", "unlimited")


def _alternative_limits(preferences: Mapping[str, object]) -> Finding:
    if not _truthy(preferences.get("scheduler_enabled")):
        return Finding(OK, "alternative speed limits", "off")
    detail = "scheduled"
    window = _window(
        _number(preferences.get("schedule_from")),
        _number(preferences.get("schedule_to")),
    )
    if window:
        detail += f" {window}"
    limit = _number(preferences.get("alt_dl_limit"))
    if limit is not None and limit > 0:
        detail += f" at {_rate(limit)}"
    return Finding(
        WARN,
        "alternative speed limits",
        detail + " — turn it off or raise the alternative limit",
    )


def _active_downloads(
    preferences: Mapping[str, object], *, max_parallel: int
) -> Finding:
    active = _number(preferences.get("max_active_downloads"))
    queueing = preferences.get("queueing_enabled")
    if queueing is False:
        return Finding(
            OK,
            "active downloads",
            f"unlimited (queueing off; --max-parallel {max_parallel})",
        )
    if active is None or active <= 0:
        return Finding(
            OK,
            "active downloads",
            f"unlimited (--max-parallel {max_parallel})",
        )
    if active < max_parallel:
        return Finding(
            WARN,
            "active downloads",
            f"qBittorrent allows {int(active)}, but --max-parallel is"
            f" {max_parallel} — raise 'Maximum active downloads' to at least"
            f" {max_parallel}",
        )
    return Finding(
        OK,
        "active downloads",
        f"{int(active)} (>= --max-parallel {max_parallel})",
    )


def _peer_discovery(
    preferences: Mapping[str, object], key: str, label: str
) -> Finding:
    if key not in preferences:
        return Finding(OK, label, "not reported")
    if _truthy(preferences.get(key)):
        return Finding(OK, label, "on")
    return Finding(
        WARN,
        label,
        "off — fewer peers, lower speed; enable it in qBittorrent",
    )


def _connection(
    transfer: Mapping[str, object], preferences: Mapping[str, object]
) -> Finding:
    status = str(transfer.get("connection_status") or "").strip().lower()
    port = _number(preferences.get("listen_port"))
    suffix = f" on port {int(port)}" if port else ""
    if status == "connected":
        return Finding(OK, "listen port", f"reachable{suffix}")
    if status == "firewalled":
        return Finding(
            WARN,
            "listen port",
            f"firewalled{suffix} — forward the port or enable UPnP;"
            " unreachable peers cap speed",
        )
    if status == "disconnected":
        return Finding(
            WARN,
            "listen port",
            f"not connected{suffix} — qBittorrent has no network connection",
        )
    detail = status or "not reported"
    return Finding(OK, "listen port", detail + suffix)


def _mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return value
    return {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _truthy(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _rate(value: float) -> str:
    units = ("B/s", "KiB/s", "MiB/s", "GiB/s", "TiB/s")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}".replace(".0 ", " ")
        amount /= 1024
    return f"{amount:.1f} TiB/s"


def _window(start: float | None, end: float | None) -> str:
    """Render qBittorrent's minute-from-midnight schedule, when plausible."""

    if start is None or end is None:
        return ""
    if not (0 <= start < 1440 and 0 <= end <= 1440):
        return ""
    return f"{_clock(start)}–{_clock(end)}"


def _clock(minutes: float) -> str:
    total = int(minutes) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"
