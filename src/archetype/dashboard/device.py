"""
live machine health for the device page.

reads /proc. no extra package. cpu percent needs two samples, so the
first call after start can come back empty.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

# last /proc/stat snapshot, so the next call can diff it
_prev_cpu: tuple[int, int] | None = None


def _cpu_times() -> tuple[int, int]:
    """idle and total jiffies from the first cpu line."""
    line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
    parts = [int(x) for x in line.split()[1:]]
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    return idle, sum(parts)


def cpu_percent() -> float | None:
    """cpu busy percent since the last call. none on the first sample."""
    global _prev_cpu
    idle, total = _cpu_times()
    prev = _prev_cpu
    _prev_cpu = (idle, total)
    if prev is None:
        return None
    idle_delta = idle - prev[0]
    total_delta = total - prev[1]
    if total_delta <= 0:
        return None
    busy = 1.0 - (idle_delta / total_delta)
    return round(max(0.0, min(100.0, busy * 100.0)), 1)


def _meminfo() -> dict[str, int]:
    """/proc/meminfo values in bytes."""
    out: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        key, raw = line.split(":", 1)
        bits = raw.split()
        if not bits:
            continue
        # meminfo is kib
        out[key] = int(bits[0]) * 1024
    return out


def _uptime_seconds() -> float:
    """seconds since boot."""
    text = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
    return float(text)


def process_rss_bytes(pid: int) -> int | None:
    """resident memory of one pid, or none if it is gone."""
    path = Path(f"/proc/{pid}/status")
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def device_snapshot(daemon_pid: int | None = None) -> dict[str, Any]:
    """one live health reading for this machine."""
    mem = _meminfo()
    disk = shutil.disk_usage("/")
    load1, load5, load15 = os.getloadavg()
    total = mem.get("MemTotal", 0)
    available = mem.get("MemAvailable", 0)
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)
    daemon_rss = process_rss_bytes(daemon_pid) if daemon_pid else None
    return {
        "ok": True,
        "time": time.time(),
        "cpu_percent": cpu_percent(),
        "load": {"1": round(load1, 2), "5": round(load5, 2), "15": round(load15, 2)},
        "ram": {
            "total_bytes": total,
            "available_bytes": available,
            "used_bytes": max(0, total - available),
        },
        "swap": {
            "total_bytes": swap_total,
            "used_bytes": max(0, swap_total - swap_free),
        },
        "disk": {
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
        },
        "uptime_seconds": _uptime_seconds(),
        "daemon_rss_bytes": daemon_rss,
    }
