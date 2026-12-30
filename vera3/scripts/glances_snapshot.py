"""Publish only the dashboard counters from Glances 3 --stdout-json on Contabo."""
from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

PLUGINS = ("percpu", "mem", "fs", "diskio", "network")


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


def publish(lines: Iterable[str], target: Path) -> None:
    pending = target.with_suffix(".tmp")
    updates = samples(lines)
    next(updates, None)  # The first update has no I/O baseline.
    for sample in updates:
        pending.write_text(json.dumps(project(sample), allow_nan=False), encoding="utf-8")
        pending.replace(target)


if __name__ == "__main__":
    publish(sys.stdin, Path("/var/lib/vera3-load/snapshot.json"))
