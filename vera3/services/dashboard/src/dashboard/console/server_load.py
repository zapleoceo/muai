"""Bounded read of the host's Glances snapshot, never a proxy to a monitor."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

SNAPSHOT = Path("/run/server-load/snapshot.json")
MAX_AGE = 35
MAX_BYTES = 8192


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


class ServerLoad(BaseModel):
    enabled: bool = True
    measured_at: int | None = None
    counters: Counters | None = None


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
