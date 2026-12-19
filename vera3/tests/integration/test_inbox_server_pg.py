"""Exercise actual Room, event inserts and the Studio transaction on isolated PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.inbox import (
    audit,
    delivery,
    dispatch,
    jobs,
    repo,
    selection,
    server,
    worker,
)
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.ingest import insert_events
from vera_shared.room.task_lifecycle import claim
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

_DECIDE = dispatch.decide
ROOM = "dispatch-test"


async def _event(key, source="telegram", **kw):
    return await insert_events(
        [
            dict(
                source=source,
                source_event_id=key,
                account="fixture",
                content_text=kw.pop("content_text", "synthetic input"),
                occurred_at=utc_naive_now(),
                received_at=utc_naive_now(),
                triage_status="pending",
                **kw,
            )
        ]
    )


async def _exercise(conn, monkeypatch):
    await worker.configure(True)
    assert await jobs.activate()
    calls = []

    async def model(rows, **kw):
        calls.append(rows[0]["id"])
        if rows[0]["source"] == "whatsapp":
            return {rows[0]["id"]: {"route": "memory", "save": True}}
        return {rows[0]["id"]: {"route": "ops", "importance": 80, "brief": "private fixture"}}

    monkeypatch.setattr(dispatch, "decide", model)
    # Linked history may look exactly like a new request before triage.
    for key, content in (("history-text", "please help"), ("history-media", "")):
        event = {"source": "whatsapp", "metadata_": {"history": True}, "content_text": content}
        ident = (await _event(key, **event))[0]["event_id"]
        assert not await _event(key, **event)
        assert await server.run_one(jobs.INPUT)
        assert (await st.find(jobs.INPUT, str(ident)))["state"] == "excluded"
        assert not await st.find(repo.RECEIPT, str(ident))
    assert not calls
    assert not await server.run_one(jobs.INPUT)
    assert not await conn.fetchval("SELECT count(*) FROM room_tasks")
    assert not await conn.fetchval("SELECT count(*) FROM room_messages")
    live = (await _event("live-wa", source="whatsapp", metadata_={"history": False}))[0]["event_id"]
    assert await server.run_one(jobs.INPUT)
    assert calls == [live]
    assert (await st.find(repo.RECEIPT, str(live)))["decision"] == "memory"
    calls.clear()
    await _event("one")
    assert not await _event("one")
    ident = await conn.fetchval("SELECT id FROM events WHERE source_event_id='one'")
    assert sorted(await asyncio.gather(server.run_one(jobs.INPUT), server.run_one(jobs.INPUT))) == [
        False,
        True,
    ]
    receipt = await st.find(repo.RECEIPT, str(ident))
    assert receipt["decision"] == "action" and receipt["decision_ms"] < 15000
    assert calls == [ident]
    assert await conn.fetchval("SELECT count(*) FROM room_tasks") == 1
    assert await conn.fetchval("SELECT count(*) FROM room_messages") == 1
    assert await server.run_one(jobs.DELIVERY)
    assert await conn.fetchval("SELECT count(*) FROM room_messages") == 1
    print(
        "PASS new Telegram event before triage, duplicate, two workers, atomic delivery", flush=True
    )
    key = receipt["task_id"]
    await claim(room=ROOM, task_id=key, agent="dot", session=selection.PM, lease_seconds=300)
    await _due(conn)
    assert await server.run_one(jobs.DELIVERY)
    assert (await st.rows(jobs.DELIVERY))[0]["state"] == "accepted"
    print("PASS confirmed recipient lease", flush=True)

    async def failed(*a, **kw):
        raise TimeoutError

    monkeypatch.setattr(dispatch, "decide", failed)
    await _event("two", source="gmail", triage_metadata={"needs_action": True})
    assert await server.run_one(jobs.INPUT)
    two = await conn.fetchval("SELECT id FROM events WHERE source_event_id='two'")
    assert (await st.find(repo.RECEIPT, str(two)))["fallback"] == "TimeoutError"
    assert await server.run_one(jobs.DELIVERY)
    print("PASS model outage, internal check only", flush=True)

    await _checks(conn, monkeypatch)


async def _checks(conn, monkeypatch):
    from dashboard.console.inbox import rapid

    # An existing assignee still needs a receipt deadline. Never take a lease here.
    await open_task(
        room=ROOM,
        task_id="assigned",
        agent="fixture",
        title="Fixture",
        paths=None,
        project="Office",
        priority=1,
        next_action="Check internally",
        responsible="Acer_Inbox",
        auto_pickup=True,
    )
    for _ in range(4):
        if not await server.run_one(jobs.DELIVERY):
            break

    async def lookup():
        return await conn.fetchval("""SELECT body->>'state' FROM console_studio_items
                         WHERE kind='inbox_delivery' AND body->>'task'='assigned'""")

    assert await lookup() == "sent"
    # The server can send before the route handler returns from opening the task.
    await selection.request_pickup("assigned", "Acer_Inbox", "dot")
    assert await conn.fetchval("SELECT count(*) FROM room_messages WHERE task_id='assigned'") == 1
    assert await conn.fetchval(
        "SELECT next_checkpoint_at IS NOT NULL FROM room_tasks WHERE task_id='assigned'"
    )
    await conn.execute("""UPDATE console_studio_items SET body=body ||
        '{"due":"2000-01-01","deadline":"2000-01-01"}'::jsonb
        WHERE kind='inbox_delivery' AND body->>'task'='assigned'""")
    assert await server.run_one(jobs.DELIVERY)
    assert await lookup() == "escalated"
    bodies = await conn.fetch("SELECT body FROM room_messages WHERE task_id='assigned'")
    assert len(bodies) == 2
    assert not any("подтвердите" in row["body"] for row in bodies)
    await _due(conn)
    for _ in range(10):
        if not await server.run_one(jobs.DELIVERY):
            break
    assert await lookup() == "escalated"
    assert await conn.fetchval("SELECT count(*) FROM room_messages WHERE task_id='assigned'") == 2
    await claim(room=ROOM, task_id="assigned", agent="dot", session="Acer_Inbox", lease_seconds=300)
    await _due(conn)
    for _ in range(10):
        if not await server.run_one(jobs.DELIVERY):
            break
    assert await lookup() == "accepted"
    print("PASS preassigned task, deadline, recovery notice without confirmation request, late claim")

    async def classify(rows, **kw):
        return {rows[0]["id"]: {"route": "ops"}}

    monkeypatch.setattr(dispatch, "decide", classify)
    retry_id = (await _event("retry", source="gmail"))[0]["event_id"]
    before = await conn.fetchval("SELECT count(*) FROM room_tasks")
    original = delivery.issue

    async def crash(*args):
        await original(*args)
        raise RuntimeError("test rollback")

    with monkeypatch.context() as m:
        m.setattr(delivery, "issue", crash)
        assert await server.run_one(jobs.INPUT)
    assert await conn.fetchval("SELECT count(*) FROM room_tasks") == before
    assert not await st.find(repo.RECEIPT, str(retry_id))
    assert not await conn.fetchval(
        "SELECT count(*) FROM room_task_events WHERE kind='created' AND task_id=$1",
        f"vera-inbox-{retry_id}",
    )
    assert not await conn.fetchval(
        "SELECT count(*) FROM console_studio_items WHERE kind='inbox_delivery' AND body->>'task'=$1",
        f"vera-inbox-{retry_id}",
    )
    assert not await conn.fetchval(
        "SELECT count(*) FROM room_messages WHERE task_id=$1", f"vera-inbox-{retry_id}"
    )
    await conn.execute(
        """UPDATE console_studio_items SET body=body || '{"due":"2000-01-01"}'::jsonb
                          WHERE kind='inbox_job' AND id=$1""",
        str(retry_id),
    )
    old = await jobs.reserve(jobs.INPUT)
    assert old
    await conn.execute(
        """UPDATE console_studio_items SET body=body || '{"due":"2000-01-01"}'::jsonb
                          WHERE kind='inbox_job' AND id=$1""",
        str(retry_id),
    )
    new = await jobs.reserve(jobs.INPUT)
    assert new and old["fence"] != new["fence"]
    await rapid.process_event(old)
    assert not await st.find(repo.RECEIPT, str(retry_id))
    await rapid.process_event(new)
    await rapid.process_event(new)
    assert await conn.fetchval("SELECT count(*) FROM room_tasks") == before + 1
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM room_task_events WHERE kind='created' AND task_id=$1",
            f"vera-inbox-{retry_id}",
        )
        == 1
    )
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM room_messages WHERE task_id=$1", f"vera-inbox-{retry_id}"
        )
        == 1
    )
    assert (await st.find(repo.RECEIPT, str(retry_id)))["task_id"] == f"vera-inbox-{retry_id}"
    print("PASS rollback, stale reservation fenced, retry after restart")

    calls = []

    async def fake_chat(**kw):
        import json

        data = json.loads(kw["messages"][1]["content"])
        assert "routing" in data
        assert kw["poll_deadline_s"] <= 6
        assert kw["interactive"] is True
        assert kw["free_only"] is True
        calls.append(data["inputs"][0]["id"])
        return json.dumps({"items": [{"id": calls[-1], "action": "memory", "save": True}]}), {}

    with monkeypatch.context() as mp:
        mp.setattr(dispatch, "decide", _DECIDE)
        mp.setattr(dispatch, "chat_async", fake_chat)
        await _event("notice", metadata_={"kind": "digest"})
        await _event("outgoing", metadata_={"direction": "sent"})
        ok = (await _event("normal", source="gmail"))[0]["event_id"]
        ident = (await _event("old", source="gmail"))[0]["event_id"]
        await conn.execute(
            "UPDATE events SET received_at=timezone('UTC',now())-interval '20 seconds' WHERE id=$1",
            ident,
        )
        for _ in range(4):
            assert await server.run_one(jobs.INPUT)
        assert calls == [ok]
        assert (await st.find(repo.RECEIPT, str(ident)))["late"] is True
        print("PASS aggregate notifications filtered, source SLA breach, ordinary message")

    await _event("archived", source="gmail", metadata_={"direction": "sent"})
    async with get_session() as db:
        await db.execute(text("UPDATE events SET triage_status='done'"))
    legacy = await repo.events(dispatch=True, unified_since=utc_naive_now() - timedelta(days=1))
    assert [r["id"] for r in legacy] == [
        ident,  # The SLA fallback explicitly delegates this event for verification.
        await conn.fetchval("SELECT id FROM events WHERE source_event_id='no-replay'"),
    ]
    await worker.configure(False)
    assert (await st.find("inbox", "config"))["fast_dispatch"]
    assert not await jobs.activate()
    await worker.configure(True)
    assert await jobs.activate()
    assert await server.run_one(jobs.INPUT)
    print("PASS no double-processing by legacy worker, disable and resume")
    from contextlib import suppress

    lost = (await _event("no-listener", source="gmail"))[0]["event_id"]
    wake = asyncio.Event()
    consumer = asyncio.create_task(server._worker(jobs.INPUT, wake))
    try:
        async with asyncio.timeout(10):
            while not await st.find(repo.RECEIPT, str(lost)):
                await asyncio.sleep(0.04)
        again = (await _event("no-notify"))[0]["event_id"]
        async with asyncio.timeout(12):
            while not await st.find(repo.RECEIPT, str(again)):
                await asyncio.sleep(0.04)
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer
    print("PASS initial backlog and later input without any LISTEN connection")


async def _processes(conn):
    ident = (await _event("two-processes", metadata_={"kind": "digest"}))[0]["event_id"]
    # Launch independent event loops with separate DB pools. No provider credentials.
    root = Path(__file__).resolve().parents[2]
    script = """
import asyncio, os, sys
sys.path[:0] = sys.argv[1:]
from vera_shared.db.engine import init_engine, close_engine
from dashboard.console.inbox import jobs, server

async def main():
    await init_engine(os.environ['TEST_DATABASE_URL'])
    try:
        print("WIN" if await server.run_one(jobs.INPUT) else "EMPTY")
    finally:
        await close_engine()

asyncio.run(main())
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "TEMP",
            "TMP",
            "TEST_DATABASE_URL",
            "OFFICE_ROOM",
        }
    }
    env["DATABASE_URL"] = env["TEST_DATABASE_URL"]

    async def run():
        p = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            "-c",
            script,
            str(root / "shared"),
            str(root / "services/dashboard/src"),
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await p.communicate()
        assert p.returncode == 0
        return out.decode().strip().splitlines()[-1]

    assert sorted(await asyncio.gather(run(), run())) == ["EMPTY", "WIN"]
    assert (await st.find(repo.RECEIPT, str(ident)))["reaction"] == "notice"
    print("PASS two server processes, one receipt")


async def _server_checks(conn):
    from contextlib import suppress

    from dashboard.console.inbox import rapid

    real = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(12):
            while not (await st.find("inbox", "config")).get("fast_dispatch"):
                await asyncio.sleep(0.04)
        ident = (await _event("service-telegram", metadata_={"kind": "summary"}))[0]["event_id"]
        async with asyncio.timeout(12):
            while not await st.find(repo.RECEIPT, str(ident)):
                await asyncio.sleep(0.04)
        assert (await st.find(repo.RECEIPT, str(ident)))["reaction"] == "notice"
    finally:
        real.cancel()
        with suppress(asyncio.CancelledError):
            await real
    print("PASS running service and server intake")

    # These branches must not call the generic model.
    assert (await rapid._reaction({"id": -1, "meta": {}, "content": "", "source": "telegram"}, 6))[
        "reaction"
    ] == "media"
    assert rapid._fallback({"nature": None, "triage": {}})["route"] == "fallback"
    await open_task(
        room=ROOM,
        task_id="waiting",
        agent="fixture",
        title="Waiting",
        project="Office",
        priority=1,
        paths=None,
        next_action="Do not interrupt",
        responsible="Acer_Inbox",
        auto_pickup=True,
    )
    await conn.execute("UPDATE room_tasks SET waiting_reason='fixture' WHERE task_id='waiting'")
    await open_task(
        room=ROOM,
        task_id="other",
        agent="fixture",
        title="Other",
        project="Office",
        priority=1,
        paths=None,
        next_action="Do not guess",
        responsible="UnknownFixtureSession",
        auto_pickup=True,
    )
    for _ in range(14):
        if not await server.run_one(jobs.DELIVERY):
            break
    assert not await conn.fetchval("SELECT count(*) FROM room_messages WHERE task_id='waiting'")
    assert (
        await conn.fetchval("""SELECT count(*) FROM room_messages
                   WHERE task_id='other' AND to_agent='dot'""")
        == 1
    )
    assert (
        await conn.fetchval("SELECT responsible FROM room_tasks WHERE task_id='other'")
        == "UnknownFixtureSession"
    )

    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "fast_paused": True, "fast_dispatch": False})
    assert not await jobs.activate()
    before = await conn.fetchval("SELECT count(*) FROM console_studio_items WHERE kind='inbox_job'")
    await _event("paused")
    assert (
        await conn.fetchval("SELECT count(*) FROM console_studio_items WHERE kind='inbox_job'")
        == before
    )
    await st.put("inbox", "config", cfg)
    print("PASS paused task, unregistered executor, previous-version switch")


async def _due(conn):
    await conn.execute("""UPDATE console_studio_items SET body=body || '{"due":"2000-01-01"}'::jsonb
                       WHERE kind='inbox_delivery' AND body ? 'due'""")


def _test_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    target = make_url(url)
    assert target.host in ("localhost", "127.0.0.1")
    assert (target.username, target.database) in {("fixture", "postgres"), ("vera", "vera_test")}
    return url


@pytest.mark.asyncio
@pytest.mark.parametrize("task_id", [None, "fixture-task"])
@pytest.mark.parametrize("fallback", ["TimeoutError", None])
async def test_final_receipt_keeps_first_reaction(pg_schema_reset, task_id, fallback):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        first = {
            "at": "2026-01-01T00:00:00.123456+00:00",
            "decision_ms": 7105 if fallback else 125,
            "late": False,
            "reaction": "verify_after_triage" if fallback else "media",
            "fallback": fallback,
        }
        await st.put(repo.RECEIPT, "1", {"decision": "pending", "task_id": None, **first})
        decision = "action" if task_id else "memory"
        await dispatch.save_decision(1, decision, "fixture", task_id)

        # Read the committed receipt over an independent connection.
        reader = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
        try:
            body = await reader.fetchval(
                "SELECT body FROM console_studio_items WHERE kind=$1 AND id='1'", repo.RECEIPT
            )
        finally:
            await reader.close()
        row = json.loads(body)
        assert row["decision"] == decision
        assert row["task_id"] == task_id
        assert {key: row.get(key) for key in first} == first
    finally:
        await close_engine()


@pytest.mark.asyncio
async def test_server_queue(pg_schema_reset, monkeypatch):
    url = _test_url()
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        sql = Path(__file__).resolve().parents[2] / "infra/migrations/087_inbox_dispatch.sql"
        await worker.configure(True)
        assert not await jobs.activate()
        await conn.execute(sql.read_text(encoding="utf8"))
        await conn.execute(sql.read_text(encoding="utf8"))
        before = (await _event("no-replay", metadata_={"direction": "sent"}))[0]["event_id"]
        assert not await st.find(jobs.INPUT, str(before))
        await _exercise(conn, monkeypatch)
        await _processes(conn)
        await _server_checks(conn)
        report = await audit.report()
        assert report["gmail"]["late"] >= 1 and report["telegram"]["within_15s"] >= 1
        assert (
            report["telegram"].get("in_budget", 0) + report["telegram"].get("triage_incomplete", 0)
            == 1
        )
        assert "fixture" not in str(report)
        print("PASS personal aggregate counts, no source identifiers")
    finally:
        await conn.execute("""
            DROP TRIGGER IF EXISTS inbox_dispatch_event ON events;
            DROP TRIGGER IF EXISTS inbox_dispatch_task ON room_task_events;
            DROP FUNCTION IF EXISTS inbox_dispatch_enqueue();
        """)
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_security_notice_live_route_to_owner_feed(pg_schema_reset, monkeypatch):
    """Доверенное письмо → живой маршрут → решение → inbox_items → то, что читает экран Входящих."""
    from vera_shared.inbox import owner_actions
    from vera_shared.inbox import repo as inbox_repo

    url = _test_url()
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        # Таблицы создаёт миграция (у неё DEFAULT для steps, нужный триггеру зеркала), не ORM.
        await conn.execute("DROP TABLE IF EXISTS owner_actions; DROP TABLE IF EXISTS inbox_attempts; "
                           "DROP TABLE IF EXISTS inbox_items")
        await worker.configure(True)
        for name in ("087_inbox_dispatch.sql", "090_inbox_items.sql", "091_inbox_items_mirror.sql",
                     "092_owner_actions.sql"):
            body = (migrations / name).read_text(encoding="utf8")
            await conn.execute("\n".join(x for x in body.splitlines() if not x.startswith("\\")))
        assert await jobs.activate()

        async def model(*a, **kw):  # до модели доверенное письмо дойти не должно
            raise AssertionError("security notice must be decided by the journal")

        monkeypatch.setattr(dispatch, "decide", model)
        await owner_actions.record(system="bybit", account="fixture", action="api_settings_changed",
                                   source="duet")
        monkeypatch.setenv("OWNER_ACTIONS_AUTO_EXPECTED", "1")
        base = {"from": "Bybit <noreply@bybit.com>", "subject": "API settings changed"}
        meta = {**base, "auth_from": "bybit.com"}  # подтверждено провайдером при приёме
        expected = (await _event("sec-ok", source="gmail", metadata_=meta))[0]["event_id"]
        other = {**meta, "subject": "New login from a new device"}
        alert = (await _event("sec-bad", source="gmail", metadata_=other))[0]["event_id"]
        # Тот же заявленный From и то же записанное действие, но провайдер отправителя не подтвердил.
        forged = (await _event("sec-forged", source="gmail", metadata_=base))[0]["event_id"]
        for _ in range(3):
            assert await server.run_one(jobs.INPUT)
        forged_receipt = await st.find(repo.RECEIPT, str(forged))
        assert forged_receipt["reaction"] == "security_alert" and not forged_receipt.get("owner_action_id")
        assert "не подтверждён" in forged_receipt["reason"]
        mirror = await inbox_repo.get("event", str(forged))
        assert (mirror.kind, mirror.reaction) == ("security", "security_alert")
        assert await conn.fetchval("SELECT owner_action_id FROM inbox_items WHERE source_ref=$1",
                                   str(forged)) is None

        ok_receipt = await st.find(repo.RECEIPT, str(expected))
        bad_receipt = await st.find(repo.RECEIPT, str(alert))
        assert (ok_receipt["reaction"], ok_receipt["decision"]) == ("expected", "memory")
        assert (bad_receipt["reaction"], bad_receipt["decision"]) == ("security_alert", "memory")
        assert bad_receipt["decision_ms"] < 15000

        shown = {i.source_ref: i for i in await inbox_repo.recent(limit=50)}
        assert (shown[str(alert)].kind, shown[str(alert)].reaction, shown[str(alert)].status) == (
            "security", "security_alert", "decided")
        assert shown[str(alert)].decided_by == owner_actions.RULE
        assert (shown[str(expected)].reaction, shown[str(expected)].decided_by) == (
            "expected", owner_actions.RULE)
        row = await conn.fetchrow("SELECT owner_action_id FROM inbox_items WHERE source_ref=$1",
                                  str(expected))
        assert row["owner_action_id"] == ok_receipt["owner_action_id"]
        assert sorted(i.source_ref for i in shown.values() if i.reaction == "security_alert") == sorted(
            [str(alert), str(forged)])

        # «Это ожидаемо» закрывает именно этот элемент; повторная запись документа его не откатывает.
        made = await owner_actions.mark_expected(
            shown[str(alert)].id, system="bybit", account="fixture", action="login_new_device",
            recorded_by="owner")
        await st.put(repo.RECEIPT, str(alert), {**bad_receipt, "touched": True})
        after = await inbox_repo.get("event", str(alert))
        assert (after.reaction, after.decided_by) == ("expected", "owner:owner")
        assert await conn.fetchval("SELECT owner_action_id FROM inbox_items WHERE source_ref=$1",
                                   str(alert)) == made.id
    finally:
        await conn.execute("""
            DROP TRIGGER IF EXISTS inbox_dispatch_event ON events;
            DROP TRIGGER IF EXISTS inbox_dispatch_task ON room_task_events;
            DROP FUNCTION IF EXISTS inbox_dispatch_enqueue();
        """)
        await conn.close()
        await close_engine()
