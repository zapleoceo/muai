"""Интеграционное дерево Офиса на живом Postgres (Dot): один победитель среди реализаций —
серверный исполнитель брокера, его дубль accept и клиент канарейки A на тот же офер;
откат accept после взятых блокировок не оставляет ни аренды, ни расхода ёмкости, ни
прогона, а следующий раунд выдаёт задачу один раз. Только синтетика: брокер — фейк."""
from __future__ import annotations

import asyncio
import functools
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

from office_broker_fake import FakeBroker
from office_e4_synthetic import (
    SyntheticAccess,
    accept_offer,
    offered,
    open_task,
    outcome,
    ready_executor,
    router,
    set_policy,
)

# модули scripts/ — через importlib, как в tests/unit/test_office_canary_a_e2e.py
sessions = importlib.import_module("executor_sessions")
OfferHandler = importlib.import_module("executor_offers").OfferHandler
ToolError = importlib.import_module("room_mcp_client").ToolError

BROKER = "broker-claude"
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    # под нагрузкой CI решение роутера дольше боевых 0,5 с; таймаут здесь не проверяется
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{BROKER}:primary,claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{BROKER}=claude@acc-main")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _broker_ready(db, broker: FakeBroker):
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_config import parse_workers

    (worker,) = parse_workers(f"{BROKER}=claude@acc-main")
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess())
    await ex.register()
    await ex.tick()  # проба → ready
    await set_policy(db, [BROKER, "claude"])
    return ex


def _canary_call(monkeypatch, loop: asyncio.AbstractEventLoop):
    """Клиент канарейки A ходит в настоящие MCP-инструменты исполнителя и задач."""
    from mcp.server.mcpserver import MCPServer
    from vera_mcp import office_executor_tools, room_task_tools
    from vera_shared.office.dispatch import accept

    for module in (office_executor_tools, room_task_tools):
        monkeypatch.setattr(module, "client_of", lambda ctx: "claude")
    monkeypatch.setattr(accept, "office_accept",
                        functools.partial(accept.office_accept, access=SyntheticAccess()))
    monkeypatch.setenv(office_executor_tools.ENV, "claude")
    server = MCPServer("canary-a")
    for tool in (*office_executor_tools.EXECUTOR_TOOLS, room_task_tools.room_task_history,
                 room_task_tools.room_task_release):
        server.tool()(tool)

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        future = asyncio.run_coroutine_threadsafe(server.call_tool(name, arguments), loop)
        try:
            result = future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001 — так SDK превращает отказ в текст
            raise ToolError(str(exc)) from None
        return result.structured_content or json.loads(result.content[0].text)
    return call


async def _counts(db, task_id: str) -> tuple[list[str], int]:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow

    async with db() as s:
        kinds = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == task_id))).scalars().all()
        accepted = (await s.execute(select(func.count()).select_from(OfficeOfferRow).where(
            OfficeOfferRow.task_id == task_id,
            OfficeOfferRow.state == "accepted"))).scalar_one()
    return list(kinds), accepted


async def test_one_winner_across_broker_duplicate_and_canary_a(pg_db, monkeypatch, tmp_path):
    from vera_shared.db.models_room import RoomTaskRow

    broker = FakeBroker()
    ex = await _broker_ready(pg_db, broker)
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")  # готов только брокер — офер адресован ему
    assert offer.executor_id == ex.holder.instance_id
    claude = await ready_executor("claude")
    root, work = tmp_path / "sessions", tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    sessions.write_beacon(sessions.Beacon("s1", str(work), ("Office",), os.getpid(),
                                          time.time()), root)
    handler = OfferHandler(_canary_call(monkeypatch, asyncio.get_running_loop()), root=root)
    ref = {"offer_id": offer.offer_id, "offer_epoch": offer.offer_epoch}

    adapter, duplicate, canary = await asyncio.gather(
        outcome(ex.consider(ref)),
        outcome(accept_offer(ex.holder.instance, offer, principal=BROKER)),
        asyncio.to_thread(handler.handle, claude, ref))

    assert adapter == "accepted" and canary in ("offer_lost", "not_allowed")
    # дубль того же экземпляра — либо отказ, либо ровно тот же Accepted (повтор CAS)
    assert isinstance(duplicate, Exception) or duplicate.fencing_token == 1
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
    assert (task.lease_holder, task.holder_instance, task.fencing_token) == (
        BROKER, ex.holder.instance_id, 1)
    kinds, accepted = await _counts(pg_db, "t1")
    assert kinds.count("claimed") == 1 and kinds.count("offer_accepted") == 1 and accepted == 1
    assert len(broker.submitted) == 1 and list(ex.runs) == [("main", "t1")]


async def test_failed_accept_rolls_back_and_the_next_round_runs_once(pg_db, monkeypatch):
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import accept, live
    from vera_shared.office.registry import registry_repo
    from vera_shared.timeutil import utc_naive_now

    real_record = accept.record_event

    async def failing_record(s, **kw):
        if kw["kind"] == "offer_accepted":  # аренда и офер уже изменены под блокировками
            raise RuntimeError("injected accept failure")
        return await real_record(s, **kw)

    broker = FakeBroker()
    ex = await _broker_ready(pg_db, broker)
    await open_task(pg_db, "t1")
    first = await offered(pg_db, "t1")
    monkeypatch.setattr(accept, "record_event", failing_record)
    with pytest.raises(RuntimeError, match="injected"):
        await ex.tick()
    monkeypatch.setattr(accept, "record_event", real_record)

    async with pg_db() as s:
        row = await s.get(OfficeOfferRow, first.offer_id)
        task = await s.get(RoomTaskRow, ("main", "t1"))
        leases = await registry_repo.live_leases(s, [ex.holder.instance_id], utc_naive_now())
    assert (row.state, row.accepted_fencing) == ("sent", None)
    assert (task.status, task.lease_holder, task.fencing_token) == ("open", None, 0)
    assert leases == {} and broker.submitted == [] and ex.runs == {}
    kinds, accepted = await _counts(pg_db, "t1")
    assert "claimed" not in kinds and "offer_accepted" not in kinds and accepted == 0

    async with pg_db() as s:  # окно раунда 1 прошло: следующий раунд — новый офер
        row = await s.get(OfficeOfferRow, first.offer_id)
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.created_at -= timedelta(seconds=10)
        row.expires_at = task.created_at + timedelta(seconds=5)
        await s.commit()
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        states = (await s.execute(select(OfficeOfferRow.round, OfficeOfferRow.state)
                                  .order_by(OfficeOfferRow.round))).all()
    assert [tuple(r) for r in states] == [(1, "expired"), (3, "accepted")]
    assert (task.lease_holder, task.fencing_token) == (BROKER, 1)
    kinds, accepted = await _counts(pg_db, "t1")
    assert kinds.count("claimed") == 1 and accepted == 1 and len(broker.submitted) == 1
