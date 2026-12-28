"""Bound optional PM work and account for a sweep without card or agent data."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass

log = logging.getLogger(__name__)
_cursor: dict[str, str] = {}


def rotate(stage: str, keys: list[str]) -> Iterator[str]:
    """Save the next key before awaiting a row. A timeout must not pin the front."""
    first = _cursor.get(stage)
    if first in keys:
        pos = keys.index(first)
        keys = keys[pos:] + keys[:pos]
    for pos, key in enumerate(keys):
        _cursor[stage] = keys[(pos + 1) % len(keys)]
        yield key
    _cursor.pop(stage, None)


async def optional(name: str, step: Callable[[], Awaitable[object]], *, timeout_s: float = 8) -> bool:
    """Use a fixed step name. Only the local timeout expires here, never a parent cancellation."""
    try:
        async with asyncio.timeout(timeout_s):
            await step()
    except Exception as exc:  # noqa: BLE001 - independent step; never log task data
        log.warning("Office PM step deferred: %s (%s)", name, type(exc).__name__)
        return False
    return True


@dataclass
class Sweep:
    total: int
    early: int = 0
    excluded: int = 0
    scheduled: int = 0
    due: int = 0
    attempted: int = 0
    busy: int = 0
    errors: int = 0

    def report(self, actions: int) -> None:
        log.info("Office PM sweep total=%d early=%d excluded=%d scheduled=%d due=%d "
                 "attempted=%d deferred=%d busy_or_gone=%d actions=%d errors=%d",
                 self.total, self.early, self.excluded, self.scheduled, self.due,
                 self.attempted, self.due - self.attempted, self.busy, actions, self.errors)
