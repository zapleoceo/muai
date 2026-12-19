"""D1 тень: пишет только dispatcher_shadow, одно решение на входящее, по умолчанию служба выключена."""
import asyncio
import json
import logging
from datetime import timedelta

import httpx
import pytest
from server_dispatcher import service, shadow, shadow_store
from server_dispatcher.decide import Ports, decide
from server_dispatcher.queue_client import QueueResult, broker_http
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


async def test_run_shadow_reports_and_stops(sqlite_db, monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(service, "HEARTBEAT", tmp_path / "alive")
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
    assert (tmp_path / "alive").exists()


async def test_heartbeat_only_after_successful_pass(monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(service, "HEARTBEAT", tmp_path / "alive")
    stop = asyncio.Event()

    async def broken(p, cursor):
        stop.set()
        raise ConnectionError("db down: password=hunter2")

    monkeypatch.setattr(shadow, "pass_once", broken)
    ports = Ports(context=FakeContext(), queue=FakeQueue(ok_result()), owner_rules=_rules,
                  clock=Clock(utc_naive_now()))
    await service.run_shadow(ports, stop)
    assert not (tmp_path / "alive").exists()
    assert "shadow pass failed: ConnectionError" in caplog.text and "hunter2" not in caplog.text


async def test_failed_decision_still_measured(sqlite_db):
    now = utc_naive_now()
    [ident] = await _items(sqlite_db, ("event", "501", now))

    class Broken(FakeQueue):
        async def ask(self, messages, deadline_s, idem_key):
            raise RuntimeError("client bug")

    cursor = await shadow.pass_once(_ports(Broken(ok_result()), now + timedelta(seconds=2)), 0)
    assert cursor == ident
    async with sqlite_db() as s:
        row = await s.scalar(select(DispatcherShadowRow))
    assert (row.reaction, row.sla_state, row.decided_by) == ("needs_owner", "breach_model", "rule:error")
    assert row.steps[-1]["step"] == "error" and row.steps[-1]["detail"] == "RuntimeError"


async def test_cursor_held_at_first_unrecorded_item(sqlite_db, monkeypatch):
    now = utc_naive_now()
    first, second = await _items(sqlite_db, ("event", "1", now), ("event", "2", now))
    real = shadow_store.record

    async def flaky(item, decision):
        if item.id == first:
            raise OSError("db blip")
        return await real(item, decision)

    monkeypatch.setattr(shadow_store, "record", flaky)
    ports = _ports(FakeQueue(ok_result()), now)
    assert await shadow.pass_once(ports, 0) == first - 1
    monkeypatch.setattr(shadow_store, "record", real)
    assert await shadow.pass_once(ports, first - 1) == second
    assert await shadow_store.seen([first, second]) == {first, second}


async def test_shadow_real_path_with_keyed_broker(sqlite_db, monkeypatch):
    """inbox_items → настоящие QueueClient и ContextClient против HTTP-моков → строка тени."""
    key = "shadow-project-key"
    for name, value in (("BROKER_URL", "http://broker"), ("DISPATCHER_BROKER_KEY", key),
                        ("SEARCH_URL", "http://search"), ("INTERNAL_SECRET", "s")):
        monkeypatch.setenv(name, value)
    seen: list[httpx.Request] = []

    def broker(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("X-Project-Key") != key:
            return httpx.Response(401, json={"detail": "invalid project key"})
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": 7, "status": "pending"})
        return httpx.Response(200, json={"status": "done", "text": ok_result().text,
                                         "route": ok_result().route})

    def search(request: httpx.Request) -> httpx.Response:
        assert "X-Project-Key" not in request.headers
        return httpx.Response(200, json={"thread": [{"author": "A", "at": "t", "text": "привет"}],
                                         "degraded": False})

    now = utc_naive_now()
    [ident] = await _items(sqlite_db, ("event", "501", now))
    async with httpx.AsyncClient(transport=httpx.MockTransport(search)) as s_http, \
            broker_http(key, transport=httpx.MockTransport(broker)) as b_http:
        await shadow.pass_once(service.build_ports(s_http, b_http), 0)
    async with sqlite_db() as s:
        row = await s.scalar(select(DispatcherShadowRow))
    assert (row.item_id, row.reaction, row.decided_by) == (
        ident, "reply_needed", "queue:agent.server-dispatcher@3/2")
    assert [r.method for r in seen] == ["POST", "GET"]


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
    monkeypatch.setenv("BROKER_PROJECT_KEY", "secret-broker-key")  # ключ Веры не подменяет свой

    async def no_db(*_a, **_k):
        raise AssertionError("unconfigured shadow must not start")

    async def beat():
        return None

    monkeypatch.setattr(service, "init_engine", no_db)
    monkeypatch.setattr(service, "_heartbeat", beat)
    await service.main()
    assert "DISPATCHER_BROKER_KEY" in caplog.text and "secret-broker-key" not in caplog.text


async def test_build_ports_reads_queue_name(monkeypatch):
    for name in service.REQUIRED:
        monkeypatch.setenv(name, "http://x" if name.endswith("URL") else "k")
    monkeypatch.setenv("DISPATCHER_QUEUE", "chat-fast")
    ports = service.build_ports(None, None)
    assert ports.queue.queue == "chat-fast"
    monkeypatch.delenv("DISPATCHER_QUEUE")
    assert service.build_ports(None, None).queue.queue == "agent.server-dispatcher"
    assert json.dumps(service.missing_config()) == "[]"
