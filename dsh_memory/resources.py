"""Small, dependency-free host resource probes for scheduling local LLM work."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any


def memory_available_mb() -> float | None:
    try:
        info = Path("/proc/meminfo").read_text().splitlines()
    except OSError:
        return None
    values: dict[str, int] = {}
    for line in info:
        key, _, rest = line.partition(":")
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0])
    kb = values.get("MemAvailable")
    if kb is None:
        kb = values.get("MemFree", 0) + values.get("Buffers", 0) + values.get("Cached", 0)
    return kb / 1024.0 if kb else None


def _cpu_sample() -> tuple[int, int] | None:
    try:
        line = Path("/proc/stat").read_text().splitlines()[0]
    except (OSError, IndexError):
        return None
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in parts[1:]]
    except ValueError:
        return None
    # user nice system idle iowait irq softirq steal guest guest_nice
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals[:8])
    return idle, total


def cpu_percent(interval: float = 0.2) -> float | None:
    first = _cpu_sample()
    if first is None:
        return None
    time.sleep(max(0.05, min(1.0, interval)))
    second = _cpu_sample()
    if second is None:
        return None
    idle_delta = second[0] - first[0]
    total_delta = second[1] - first[1]
    if total_delta <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta)))


def snapshot(interval: float = 0.2) -> dict[str, Any]:
    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        load1 = load5 = load15 = None
    cpu = cpu_percent(interval)
    load_percent = None
    if load1 is not None:
        load_percent = max(0.0, min(100.0, (float(load1) / max(1, os.cpu_count() or 1)) * 100.0))
    # Some proot/container /proc/stat views only advance the idle counter.
    # In that case the 1-minute load average is a safer approximation than
    # reporting a fake 0% and starting the LLM under heavy load.
    if cpu is None or (cpu < 1.0 and load_percent is not None and load_percent > 5.0):
        cpu = load_percent
    return {
        "cpu_percent": cpu,
        "cpu_source": "proc_stat" if cpu is not None and load_percent is not None and cpu != load_percent else ("loadavg" if load_percent is not None else None),
        "memory_available_mb": memory_available_mb(),
        "load1": load1,
        "load5": load5,
        "load15": load15,
        "cpu_count": os.cpu_count() or 1,
        "sampled_at": int(time.time() * 1000),
    }


def evaluate(
    metrics: dict[str, Any],
    *,
    cpu_max_percent: float,
    mem_min_mb: float,
    hard_mem_min_mb: float | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Return whether the host is calm enough to start local LLM work."""
    mem = metrics.get("memory_available_mb")
    cpu = metrics.get("cpu_percent")
    if mem is not None and mem < (hard_mem_min_mb if force and hard_mem_min_mb is not None else mem_min_mb):
        return False, f"memory {mem:.0f}MB below threshold"
    if not force and cpu is not None and cpu > cpu_max_percent:
        return False, f"cpu {cpu:.0f}% above threshold"
    if mem is None and cpu is None:
        return True, "resource probes unavailable; allowing"
    return True, "ok"
