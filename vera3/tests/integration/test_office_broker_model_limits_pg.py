"""Предел модели на PostgreSQL: два одновременных взятия не занимают одно место вдвоём."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "unit")]

from office_e4_synthetic import SyntheticAccess, open_task  # noqa: E402
from test_office_broker_admission import pickup  # noqa: E402, F401
from test_office_broker_executor import MODEL, env  # noqa: E402, F401
from test_office_broker_model_limits import (  # noqa: E402
    _broker,
    _executor,
    _running,
    _worker,
)
from test_room_pg import pg_db, pytestmark  # noqa: E402, F401


@pytest.mark.parametrize("attempt", range(3))
async def test_simultaneous_pickups_respect_the_model_limit(pg_db, pickup, monkeypatch, attempt):  # noqa: F811
    from vera_shared.office.batch_queue import BatchQueue
    from vera_shared.office.executors import broker_pickup
    from vera_shared.office.executors.broker_model_gate import model_gate

    broker, worker = _broker(), _worker({MODEL: 2}, (MODEL,))
    ex = await _executor(pg_db, broker, worker)
    for n in range(4):
        await open_task(pg_db, f"t{n}")
    gate, free = await model_gate(worker, broker), (await broker.capacity(worker.capability)).projects
    barrier, look = asyncio.Barrier(4), BatchQueue._look

    async def together(self, *args):
        found = await look(self, *args)
        await barrier.wait()
        return found

    monkeypatch.setattr(BatchQueue, "_look", together)
    taken = await asyncio.wait_for(asyncio.gather(*(
        broker_pickup.pick_task(ex._held(), free, SyntheticAccess(), gate=gate) for _ in range(4))), 30)
    assert sum(one is not None for one in taken) == 2 and await _running() == {MODEL: 2}
