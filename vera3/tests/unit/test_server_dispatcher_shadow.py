"""D1 тень: пишет только dispatcher_shadow, одно решение на входящее, по умолчанию служба выключена."""
import asyncio
import json
import logging
from datetime import timedelta

import pytest
from server_dispatcher import service, shadow, shadow_store
from server_dispatcher.decide import Ports, decide
from server_dispatcher.queue_client import QueueResult
from sqlalchemy import inspect, select, text
from test_server_dispatcher_core import (
    SECRET_TEXT,
    Clock,
    FakeContext,
    FakeQueue,
    _rules,
    ok_result,
)
from vera_shared.db.models_dispatcher import DispatcherShadowRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _items(db, *specs) -> list[int]:
    async with db() as s:
        rows = [InboxItemRow(source_kind=kind, source_ref=ref, source="telegram", status="new",
                             received_at=at, occurred_at=at, kind="message", steps=[],
                             updated_at=at) for kind, ref, at in specs]
        s.add_all(rows)
        await s.commit()
        return [r.id for r in rows]


async def _snapshot(db) -> dict[str, list]:
    """Все строки всех таблиц, кроме собственной таблицы тени."""
    async with db() as s:
        names = await s.run_sync(lambda sync: inspect(sync.bind).get_table_names())
        return {n: [tuple(r) for r in (await s.execute(text(f'SELECT * FROM "{n}"'))).all()]
                for n in sorted(names) if n != "dispatcher_shadow"}


def _ports(queue: FakeQueue, at) -> Ports:
    return Ports(context=FakeContext(), queue=queue, owner_rules=_rules, clock=Clock(at))


async def test_shadow_writes_only_its_own_table(sqlite_db):
    now = utc_naive_now()
    await _items(sqlite_db, ("event", "501", now), ("transaction", "tx-1", now))
    before = await _snapshot(sqlite_db)
    cursor = await shadow.pass_once(_ports(FakeQueue(ok_result()), now + timedelta(seconds=2)), 0)
    assert cursor > 0
    assert await _snapshot(sqlite_db) == before
    async with sqlite_db() as s:
        rows = list(await s.scalars(select(DispatcherShadowRow).order_by(DispatcherShadowRow.item_id)))
        assert await s.scalar(select(RoomTaskRow.task_id)) is None
    assert [(r.reaction, r.decided_by) for r in rows] == [
        ("reply_needed", "queue:agent.server-dispatcher@3/2"), ("to_finance", "rule:transaction")]
    assert rows[0].decision_ms == 2000 and rows[0].sla_state == "in_time"
    assert rows[0].proposal["needs_reply"] is True and rows[0].steps[-1]["step"] == "decided"


async def test_shadow_idempotent_per_item(sqlite_db):
    now = utc_naive_now()
    [ident] = await _items(sqlite_db, ("event", "501", now))
    queue = FakeQueue(ok_result())
    ports = _ports(queue, now + timedelta(seconds=1))
    await shadow.pass_once(ports, 0)
    await shadow.pass_once(ports, 0)  # перезапуск службы: курсор с нуля
    assert len(queue.calls) == 1 and queue.calls[0][2] == f"d1-shadow-{ident}"
    later = FakeQueue(QueueResult("refused_policy", 5, error_kind="policy"))
    item = (await shadow.inbox_repo.after(0, since=now - timedelta(minutes=1)))[0]
    second = await decide(item, _ports(later, now + timedelta(seconds=30)), idem_prefix="x")
    assert await shadow_store.record(item, second) is False
    async with sqlite_db() as s:
        rows = list(await s.scalars(select(DispatcherShadowRow)))
    assert len(rows) == 1 and rows[0].reaction == "reply_needed" and rows[0].decision_ms == 1000


async def test_shadow_skips_items_outside_window(sqlite_db):
    now = utc_naive_now()
    await _items(sqlite_db, ("event", "1", now - timedelta(hours=1)))
    queue = FakeQueue(ok_result())
    assert await shadow.pass_once(_ports(queue, now), 0) == 0
    assert queue.calls == []


async def test_shadow_log_has_no_contents(sqlite_db, caplog):
    caplog.set_level(logging.DEBUG)
    now = utc_naive_now()
    await _items(sqlite_db, ("event", "501", now))
    await shadow.pass_once(_ports(FakeQueue(ok_result()), now), 0)
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("server_dispatcher"))
    assert "reaction=reply_needed" in ours
    for needle in (SECRET_TEXT, "Просит счёт", "вопрос"):
        assert needle not in ours


async def test_sla_summary(sqlite_db):
    now = utc_naive_now()
    await _items(sqlite_db, ("event", "1", now), ("event", "2", now - timedelta(seconds=20)))
    await shadow.pass_once(_ports(FakeQueue(ok_result()), now + timedelta(seconds=1)), 0)
    summary = await shadow_store.sla_summary(now - timedelta(hours=1))
    assert summary.total == 2 and summary.in_time_share == 0.5
    assert summary.fallback_share == 0.5 and summary.p95_ms == 21_000
    assert (await shadow_store.sla_summary(now + timedelta(hours=1))).total == 0


async def test_run_shadow_reports_and_stops(sqlite_db, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    now = utc_naive_now()
    await _items(sqlite_db, ("event", "1", now))
    clock = Clock(now)
    ports = Ports(context=FakeContext(), queue=FakeQueue(ok_result()), owner_rules=_rules, clock=clock)
    stop = asyncio.Event()
    real = shadow.pass_once

    async def tick(p, cursor):
        clock.at += service.REPORT_EVERY
        result = await real(p, cursor)
        stop.set()
        return result

    monkeypatch.setattr(shadow, "pass_once", tick)
    await service.run_shadow(ports, stop)
    assert "shadow sla 1h: decided=1" in caplog.text


async def test_service_off_by_default_stays_idle(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.delenv("DISPATCHER_MODE", raising=False)
    beats = []

    async def no_db(*_a, **_k):
        raise AssertionError("off must not touch the database")

    async def beat():
        beats.append(1)

    monkeypatch.setattr(service, "init_engine", no_db)
    monkeypatch.setattr(service, "_heartbeat", beat)
    await service.main()
    assert beats == [1] and "DISPATCHER_MODE=off" in caplog.text


async def test_shadow_without_config_stays_idle(monkeypatch, caplog):
    monkeypatch.setenv("DISPATCHER_MODE", "shadow")
    for name in service.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BROKER_PROJECT_KEY", "secret-broker-key")

    async def no_db(*_a, **_k):
        raise AssertionError("unconfigured shadow must not start")

    async def beat():
        return None

    monkeypatch.setattr(service, "init_engine", no_db)
    monkeypatch.setattr(service, "_heartbeat", beat)
    await service.main()
    assert "BROKER_URL" in caplog.text and "secret-broker-key" not in caplog.text


async def test_build_ports_reads_queue_name(monkeypatch):
    for name in service.REQUIRED:
        monkeypatch.setenv(name, "http://x" if name.endswith("URL") else "k")
    monkeypatch.setenv("DISPATCHER_QUEUE", "chat-fast")
    ports = service.build_ports(None)
    assert ports.queue.queue == "chat-fast"
    monkeypatch.delenv("DISPATCHER_QUEUE")
    assert service.build_ports(None).queue.queue == "agent.server-dispatcher"
    assert json.dumps(service.missing_config()) == "[]"
