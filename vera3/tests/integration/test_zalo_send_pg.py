"""Concurrent Zalo requests use the production PostgreSQL task lock and a fake receiver."""
from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))

from test_zalo_send import RID, RID2, card, checked, journal, step
from test_zalo_send import zalo as _unit_receiver
from vera_mcp import zalo_send
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import outbound
from vera_shared.office.outbound_message import SendRefused

zalo = _unit_receiver

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS")
                       or not os.environ.get("TEST_DATABASE_URL"),
                       reason="requires isolated PostgreSQL test database"),
]


@pytest_asyncio.fixture
async def sqlite_db(pg_schema_reset) -> AsyncIterator[None]:
    """Use PostgreSQL under the database fixture name expected by the unit receiver fixture."""
    await close_engine()
    engine = await init_engine(os.environ["TEST_DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            assert conn.dialect.name == "postgresql"
            await pg_schema_reset(conn)
        yield
    finally:
        await close_engine()


async def test_parallel_starts_send_once(zalo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    task_id = await checked(request_id=RID)
    starters = 4
    pids: set[int] = set()
    arrived = asyncio.Event()
    lock_row, require_ready = outbound._row, zalo_send.require_ready

    async def observe_lock(db: AsyncSession, room: str, ident: str) -> RoomTaskRow:
        if not arrived.is_set():
            pid = await db.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            pids.add(pid)
            if len(pids) == starters:
                arrived.set()
        return await lock_row(db, room, ident)

    async def wait_for_contenders() -> None:
        await arrived.wait()
        await require_ready()

    # The first start holds the actual row lock until the other transactions are competing.
    monkeypatch.setattr(outbound, "_row", observe_lock)
    monkeypatch.setattr(zalo_send, "require_ready", wait_for_contenders)
    async with asyncio.timeout(10):
        results = await asyncio.gather(*(step("start", task_id, request_id=RID) for _ in range(starters)),
                                       return_exceptions=True)
    assert len(pids) == starters
    assert zalo.ready_calls == len(zalo.sent) == 1
    assert sum(isinstance(r, dict) and r["step"] == "sent" and not r.get("duplicate") for r in results) == 1
    assert all(
        (isinstance(r, dict) and r["step"] == "sent")
        or (isinstance(r, SendRefused) and ("unknown" in str(r) or str(r) == "send_not_prepared"))
        for r in results
    )
    assert [e.data["send"]["step"] for e in await journal(task_id)] == [
        "prepared", "checked", "started", "sent"]


async def test_prepare_crossing_start_cannot_open_a_second_send(zalo: SimpleNamespace) -> None:
    task_id = await checked(request_id=RID)
    results = await asyncio.gather(
        step("start", task_id, request_id=RID), step("prepare", task_id, request_id=RID2),
        step("prepare", task_id, request_id=RID), return_exceptions=True)
    steps = [e.data["send"]["step"] for e in await journal(task_id)]
    assert len(zalo.sent) <= 1 and steps.count("started") == len(zalo.sent)
    await step("start", task_id, request_id=RID2)
    assert len(zalo.sent) <= 2
    started = [e.data["send"]["request_id"] for e in await journal(task_id)
               if e.data["send"]["step"] == "started"]
    assert len(started) == len(set(started)), "one delivery per request_id"
    assert not any(isinstance(r, Exception) and not isinstance(r, SendRefused) for r in results)


async def test_parallel_prepares_do_not_request_confirmation(zalo: SimpleNamespace) -> None:
    task_id = await card()
    rids = (RID, RID2, "req-0003-cccc")
    results = await asyncio.gather(*(step("prepare", task_id, request_id=rid) for rid in rids))
    prepared = [e.data["send"] for e in await journal(task_id) if e.data["send"]["step"] == "prepared"]
    assert {s["request_id"] for s in prepared} == set(rids)
    assert all(result["check_enough"] and result["confirm_code"] is None for result in results)
