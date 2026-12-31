"""Bounded read of the host's Glances snapshot, never a proxy to a monitor."""
from __future__ import annotations

import os
import time
from pathlib import Path
from statistics import fmean
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

SNAPSHOT = Path("/run/server-load/snapshot.json")
HISTORY = Path("/run/server-load/history.csv")
MAX_AGE = 35
MAX_BYTES = 8192
ROW_BYTES = 100  # upper bound of one minute in the history file
Period = Literal["hour", "day", "week"]
STEPS = {"hour": (60, 60), "day": (144, 600), "week": (168, 3600)}  # points, seconds in a point
SERIES = ("cpu", "core", "ram", "disk", "read", "write", "rx", "tx")


class Counters(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    cores: list[Annotated[float, Field(ge=0, le=100)]] = Field(min_length=1, max_length=512)
    ram_used: NonNegativeInt
    ram_total: PositiveInt
    disk_used: NonNegativeInt
    disk_total: PositiveInt
    read_bps: NonNegativeInt
    write_bps: NonNegativeInt
    rx_bps: NonNegativeInt
    tx_bps: NonNegativeInt


class History(BaseModel):
    start: int
    step: int
    series: dict[str, list[float | None]]


class ServerLoad(BaseModel):
    enabled: bool = True
    measured_at: int | None = None
    counters: Counters | None = None
    history: History | None = None


def read_load() -> ServerLoad:
    try:
        with SNAPSHOT.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not 0 <= time.time() - info.st_mtime <= MAX_AGE or info.st_size > MAX_BYTES:
                return ServerLoad()
            counters = Counters.model_validate_json(stream.read(MAX_BYTES))
    except FileNotFoundError:
        return ServerLoad(enabled=False)
    except (OSError, ValueError):
        return ServerLoad()
    if counters.ram_used > counters.ram_total or counters.disk_used > counters.disk_total:
        return ServerLoad()
    return ServerLoad(measured_at=int(info.st_mtime), counters=counters)


def read_history(period: Period) -> History:
    """Minutes averaged into a fixed number of points; a point without minutes stays empty."""
    points, step = STEPS[period]
    first = (int(time.time()) - 60) // step - points + 1  # the current minute is not written yet
    buckets: list[list[list[str]]] = [[] for _ in range(points)]
    try:
        with HISTORY.open("rb") as stream:
            skip = os.fstat(stream.fileno()).st_size - points * step // 60 * ROW_BYTES
            if skip > 0:
                stream.seek(skip)
                stream.readline()
            rows = stream.read().decode("ascii").splitlines()
    except FileNotFoundError:
        rows = []
    for row in rows:
        minute, *values = row.split(",")
        index = int(minute) // step - first
        if 0 <= index < points:
            buckets[index].append(values)

    def mean(bucket: list[list[str]], column: int) -> float | None:
        known = [float(values[column]) for values in bucket if values[column]]
        return round(fmean(known), 1) if known else None

    return History(start=first * step, step=step, series={
        name: [mean(bucket, column) for bucket in buckets] for column, name in enumerate(SERIES)})


def load_view(period: Period) -> ServerLoad:
    load = read_load()
    if load.enabled:
        load.history = read_history(period)
    return load
