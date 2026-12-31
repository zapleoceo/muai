"""Publish only the dashboard counters from Glances 3 --stdout-json on Contabo."""
from __future__ import annotations

import json
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from statistics import fmean
from typing import Any

PLUGINS = ("percpu", "mem", "fs", "diskio", "network")
HISTORY_ROWS = 8 * 24 * 60  # eight days of minutes
HISTORY_BYTES = 1_000_000


def samples(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Glances emits one plugin per line. Never join two partial refreshes."""
    group: dict[str, Any] = {}
    for line in lines:
        key, _, data = line.partition(": ")
        if key == "percpu":
            group = {}
        if key != PLUGINS[len(group)]:
            continue
        group[key] = json.loads(data)
        if key == "network":
            yield group
            group = {}


def project(sample: dict[str, Any]) -> dict[str, Any]:
    # Partitions and Docker bridges would count the same traffic multiple times.
    volume = next(x for x in sample["fs"] if x["mnt_point"] == "/")
    disk = next(x for x in sample["diskio"] if x["disk_name"] == "sda")
    net = next(x for x in sample["network"] if x["interface_name"] == "eth0")
    mem = sample["mem"]
    return {
        "cores": [cpu["total"] for cpu in sorted(sample["percpu"], key=lambda c: c["cpu_number"])],
        "ram_used": mem["total"] - mem["available"],
        "ram_total": mem["total"],
        "disk_used": volume["used"],
        "disk_total": volume["size"],
        "read_bps": round(disk["read_bytes"] / disk["time_since_update"]),
        "write_bps": round(disk["write_bytes"] / disk["time_since_update"]),
        "rx_bps": round(net["rx"] / net["time_since_update"]),
        "tx_bps": round(net["tx"] / net["time_since_update"]),
    }


def averages(minute: int, points: list[dict[str, Any]]) -> str:
    """One history row: time, CPU, busiest core, RAM, disk space (all %), then disk and network speeds."""
    columns = zip(*((
        fmean(p["cores"]), max(p["cores"]),
        100 * p["ram_used"] / p["ram_total"], 100 * p["disk_used"] / p["disk_total"],
        p["read_bps"], p["write_bps"], p["rx_bps"], p["tx_bps"],
    ) for p in points), strict=True)
    means = [fmean(column) for column in columns]
    return ",".join(map(str, [minute, *(round(v, 1) for v in means[:4]), *map(round, means[4:])])) + "\n"


def remember(history: Path, row: str) -> None:
    with history.open("a", encoding="ascii") as stream:
        stream.write(row)
    if history.stat().st_size > HISTORY_BYTES:
        pending = history.with_suffix(".tmp")
        rows = history.read_text(encoding="ascii").splitlines(keepends=True)
        pending.write_text("".join(rows[-HISTORY_ROWS:]), encoding="ascii")
        pending.replace(history)


def publish(lines: Iterable[str], target: Path) -> None:
    pending = target.with_suffix(".tmp")
    current, points = 0, []
    updates = samples(lines)
    next(updates, None)  # The first update has no I/O baseline.
    for sample in updates:
        point = project(sample)
        pending.write_text(json.dumps(point, allow_nan=False), encoding="utf-8")
        pending.replace(target)
        minute = int(time.time()) // 60 * 60
        if points and minute != current:
            remember(target.with_name("history.csv"), averages(current, points))
            points = []
        current = minute
        points.append(point)


if __name__ == "__main__":
    publish(sys.stdin, Path("/var/lib/vera3-load/snapshot.json"))
