"""Exercise actual Room, event inserts and the Studio transaction on isolated PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.inbox import (
    audit,
    catchup,
    delivery,
    dispatch,
    jobs,
    rapid,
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
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_lifecycle import claim
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

# Путь отката: сервер Пульта с моделью dispatch.decide и пакетным разбором (INBOX_TRIAGE=legacy).
# Боевой путь целиком проверяет test_inbox_live_path_pg.py.
pytestmark = pytest.mark.inbox_legacy
_DECIDE = dispatch.decide
ROOM = "dispatch-test"


async def _event(key, source="telegram", **kw):
    return await insert_events(
        [
            dict(
                source=source,
                source_event_id=key,
                account=kw.pop("account", "fixture"),
                project=kw.pop("project", "personal"),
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
    # Ordinary delivery still sends exactly one request. Protected audiences
    # are checked separately below, with no eligible private listener.
    await _event("one", project="vera")
    assert not await _event("one", project="vera")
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
    pm = await register_instance(principal="dot", session=selection.PM, label=selection.PM)
    await claim(room=ROOM, task_id=key, agent="dot", session=selection.PM, lease_seconds=300, instance=pm["instance"])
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
    private_key = f"vera-inbox-{two}"
    receipt = await st.find(repo.RECEIPT, str(two))
    assert (receipt["fallback"], receipt["decision"]) == ("TimeoutError", "pending")
    # Without a judgement there is no card, only a repeat.
    assert not await conn.fetchval("SELECT count(*) FROM room_tasks WHERE task_id=$1", private_key)

    async def recovered(rows, **kw):
        return {rows[0]["id"]: {"route": "ops"}}

    monkeypatch.setattr(dispatch, "decide", recovered)
    job = await st.find(jobs.INPUT, str(two))
    await st.put(jobs.INPUT, str(two), {**job, "due": "2000-01-01"})
    assert await server.run_one(jobs.INPUT)
    assert await server.run_one(jobs.DELIVERY)
    assert await conn.fetchval(
        "SELECT responsible FROM room_tasks WHERE task_id=$1", private_key
    ) == "Server_Dispatcher"
    assert not await conn.fetchval(
        "SELECT count(*) FROM room_messages WHERE task_id=$1", private_key
    )
    print("PASS model outage, repeat, internal check only", flush=True)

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
    retry_id = (await _event("retry", source="gmail", project="vera"))[0]["event_id"]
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
        return json.dumps({"items": [{"confidence": 0.97, "id": calls[-1], "action": "memory", "save": True}]}), {}

    with monkeypatch.context() as mp:
        mp.setattr(dispatch, "decide", _DECIDE)
        mp.setattr(dispatch, "chat_async", fake_chat)
        await _event("notice", metadata_={"kind": "digest"})
        await _event("outgoing", metadata_={"direction": "sent"})
        ok = (await _event("normal", source="gmail"))[0]["event_id"]
        ident = (await _event("old", source="gmail"))[0]["event_id"]
        await conn.execute(
            "UPDATE events SET received_at=timezone('UTC',now())-interval '35 seconds' WHERE id=$1",
            ident,
        )
        for _ in range(4):
            assert await server.run_one(jobs.INPUT)
        assert calls == [ok, ident]
        assert (await st.find(repo.RECEIPT, str(ident)))["late"] is True
        print("PASS aggregate notifications filtered, source SLA breach, ordinary message")

    await _event("archived", source="gmail", metadata_={"direction": "sent"})
    async with get_session() as db:
        await db.execute(text("UPDATE events SET triage_status='done'"))
    legacy = await repo.events(dispatch=True, unified_since=utc_naive_now() - timedelta(days=1))
    assert [r["id"] for r in legacy] == [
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
            "INBOX_TRIAGE",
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
    assert (target.username, target.database) == ("fixture", "postgres") or (
        target.username == "vera" and target.database.startswith("vera_test"))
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
async def test_inbox_resume_recovers_one_receipt(pg_schema_reset, monkeypatch):
    """Use the actual server poller, without calling a provider or switching D1."""
    from contextlib import suppress

    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("DISPATCHER_MODE", "off")
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        sql = Path(__file__).resolve().parents[2] / "infra/migrations/087_inbox_dispatch.sql"
        await conn.execute(sql.read_text(encoding="utf8"))
        await worker.configure(True)
        assert await jobs.activate()
        cfg = await st.find("inbox", "config")
        await st.put("inbox", "config", {**cfg, "fast_paused": True, "fast_dispatch": False})
        ident = str((await _event("during-pause", metadata_={"kind": "digest"}))[0]["event_id"])
        assert not await jobs.activate()
        assert await catchup.recover_missing_jobs() == 0
        assert not await st.find(jobs.INPUT, ident)
        assert not await st.find(repo.RECEIPT, ident)
        await st.put("inbox", "config", {**cfg, "fast_dispatch": False})
        runner = asyncio.create_task(server.serve())
        try:
            async with asyncio.timeout(8):
                while not (receipt := await st.find(repo.RECEIPT, ident)):
                    await asyncio.sleep(0.05)
            assert receipt["reaction"] == "notice"
            assert (await st.find(jobs.INPUT, ident))["state"] == "decided"
        finally:
            runner.cancel()
            with suppress(asyncio.CancelledError):
                await runner
        assert await catchup.recover_missing_jobs() == 0
        assert not await server.run_one(jobs.INPUT)
        assert await st.rows(repo.RECEIPT) == [receipt]
        assert not await conn.fetchval("SELECT count(*) FROM room_tasks")
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_missing_jobs_filter_and_recheck(pg_schema_reset, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setattr(catchup, "PAGE", 2)
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        sql = Path(__file__).resolve().parents[2] / "infra/migrations/087_inbox_dispatch.sql"
        await conn.execute(sql.read_text(encoding="utf8"))
        await _event("before-unified")
        await worker.configure(True)
        assert await jobs.activate()
        await worker.configure(False)
        keep = (await _event("personal", account="userbot", metadata_={"summary": True}))[0]["event_id"]
        await _event("sent", metadata_={"direction": "sent"})
        await _event("work", source="slack")
        await _event("history", source="whatsapp", metadata_={"history": True})
        await _event("hidden")
        await conn.execute("UPDATE events SET triage_status='hidden' WHERE source_event_id='hidden'")
        await _event("archive")
        await conn.execute("UPDATE events SET occurred_at=occurred_at-interval '8 days' "
                           "WHERE source_event_id='archive'")
        for key in ("active", "closed"):
            linked = (await _event(key))[0]["event_id"]
            await open_task(room=ROOM, task_id=key, agent="fixture", title="Test", paths=None,
                            project="Office", refs=[{"kind": "event", "ref": str(linked)}])
        await conn.execute("UPDATE room_tasks SET status='done' WHERE task_id='closed'")
        prior = (await _event("prior-receipt"))[0]["event_id"]
        await st.put(repo.RECEIPT, str(prior), {"decision": "pending"})
        assert await catchup.recover_missing_jobs() == 0
        cfg = await worker.configure(True)
        since = datetime.fromisoformat(cfg["unified_since"])
        # Telegram slot selection and missing-job filtering must both apply.
        primary = await repo.events(tg="primary", missing_job_since=since)
        assert [row["id"] for row in primary] == [keep]
        await st.put("inbox", "config", {**cfg, "fast_dispatch": False})
        assert await catchup._enqueue([keep], since) == 0
        await st.put("inbox", "config", {**cfg, "until": "2999-01-01"})
        assert await catchup.recover_missing_jobs() == 0
        await st.put("inbox", "config", {**cfg, "ids": [keep]})
        assert await catchup.recover_missing_jobs() == 0
        await st.put("inbox", "config", cfg)
        # Receipt committed between selection and insert must also win.
        assert await catchup._enqueue([prior], since) == 0
        assert sorted(await asyncio.gather(
            catchup.recover_missing_jobs(), catchup.recover_missing_jobs()
        )) == [0, 1]
        assert not await repo.events(tg="primary", missing_job_since=since)
        (job,) = await st.rows(jobs.INPUT)
        assert job["id"] == str(keep) and job["state"] == "queued"
        assert set(job) == {"id", "key", "at", "due", "state"}
        assert job["key"] == await conn.fetchval("""
            SELECT encode(sha256(convert_to(jsonb_build_array(source, account, source_event_id)::text,
                                            'UTF8')), 'hex') FROM events WHERE id=$1
        """, keep)
        ticket = await jobs.reserve(jobs.INPUT)
        assert await catchup._enqueue([keep], since) == 0
        assert await st.find(jobs.INPUT, str(keep)) == ticket
        await rapid.process_event(ticket)
        assert (await st.find(repo.RECEIPT, str(keep)))["reaction"] == "notice"
        assert (await st.find(repo.RECEIPT, str(prior)))["decision"] == "pending"
        assert await catchup.recover_missing_jobs() == 0
    finally:
        await conn.close()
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
        assert report["gmail"]["late"] >= 1 and report["telegram"]["within_30s"] >= 1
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
async def test_veranda_sepay_receipt_is_preserved_without_a_card_or_alert(pg_schema_reset, monkeypatch):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))

    async def unexpected(*args, **kwargs):
        pytest.fail("Routine SePay receipts need neither a model call nor a security annotation")

    monkeypatch.setattr(dispatch, "decide", unexpected)
    monkeypatch.setattr(rapid.security, "annotate", unexpected)
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        sql = Path(__file__).resolve().parents[2] / "infra/migrations/087_inbox_dispatch.sql"
        await conn.execute(sql.read_text(encoding="utf8"))
        await worker.configure(True)
        assert await jobs.activate()
        event = (await _event(
            "veranda-sepay-payment",
            metadata_={"direction": "received", "sender_username": "autopay_telebot",
                       "sender_id": 5683180860, "chat_kind": "group"},
            content_text=("- Notification\n- Reference: fixture\n- Time: fixture\n- Account: fixture\n"
                          "https://my.sepay.vn/transactions/details/123456"),
        ))[0]["event_id"]
        assert await server.run_one(jobs.INPUT)
        receipt = await st.find(repo.RECEIPT, str(event))
        assert (receipt["decision"], receipt["project"], receipt["project_rule"]) == (
            "memory", "veranda", "veranda_sepay",
        )
        assert receipt["save"] is True and receipt["task_id"] is None and "security" not in receipt
        assert await conn.fetchval("SELECT project FROM events WHERE id=$1", event) == "veranda"
        assert not await conn.fetchval("SELECT count(*) FROM room_tasks")
        assert not await conn.fetchval("SELECT count(*) FROM room_messages")
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize("inbox_store", ["kv", "tables"])
async def test_live_decision_uses_same_fence_and_receipt_as_legacy(pg_schema_reset, monkeypatch, inbox_store, tmp_path):
    from server_dispatcher.context_client import ContextResult
    from server_dispatcher.decide import Decision, Ports
    from server_dispatcher.live import _route, run_live
    from server_dispatcher.owner_rules import OwnerRules
    from server_dispatcher.queue_client import QueueResult
    from vera_shared.inbox import attempts
    from vera_shared.inbox import repo as inbox_repo

    url = _test_url()
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("INBOX_STORE", inbox_store)
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        for name in ("087_inbox_dispatch.sql", "090_inbox_items.sql", "091_inbox_items_mirror.sql"):
            sql = (migrations / name).read_text(encoding="utf8")
            await conn.execute("\n".join(line for line in sql.splitlines() if not line.startswith("\\")))
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")
        await worker.configure(True)
        assert await jobs.activate()
        ident = (await _event("live-dispatch-with-fence"))[0]["event_id"]
        item = await inbox_repo.get("event", str(ident))
        assert item
        ticket = await jobs.reserve(jobs.INPUT)
        assert ticket and not await server.run_one(jobs.INPUT)
        assert await jobs.renew(jobs.INPUT, ticket)
        now = utc_naive_now()
        entered, resume = asyncio.Event(), asyncio.Event()

        async def late_agent(row, budget):
            entered.set()
            await resume.wait()
            return {"route": "noise"}

        late = asyncio.create_task(rapid.process_event(ticket, agent=late_agent))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await conn.execute(
                "UPDATE console_studio_items SET body=jsonb_set(body,'{due}',to_jsonb($1::text)) "
                "WHERE kind='inbox_job' AND id=$2", jobs.stamp(now - timedelta(seconds=1)), str(ident))
            assert not await jobs.renew(jobs.INPUT, ticket)
            await conn.execute("UPDATE events SET received_at=$1 WHERE id=$2", now - timedelta(seconds=23), ident)
            replacement = await jobs.reserve(jobs.INPUT)
            assert replacement and replacement["fence"] != ticket["fence"]

            async def agent(row, budget):
                return _route(Decision(item.id, "assign", "queue:agent.office@4/1", 10, "in_time",
                                       now, now, attempts=[{"queue": "agent.office", "step": 1,
                                                           "provider": "codex-sub", "model": "fixture",
                                                           "outcome": "ok", "ms": 1}],
                                       served_model="fixture-reported"))

            receipt = await rapid.process_event(replacement, agent=agent, target_s=60)
            assert receipt == rapid.DispatcherReceipt(item.id, "ready", f"vera-inbox-{ident}")
        finally:
            resume.set()
            assert await late is None
        row = await inbox_repo.get("event", str(ident))
        assert row and row.task_id == f"vera-inbox-{ident}" and row.decided_by == "queue:agent.office@4/1"
        assert row.decision_ms >= 23000 and row.sla_state == "in_time"
        records = await attempts.attempts(item.id)
        assert len(records) == 1 and records[0]["model"] == "fixture"
        assert await conn.fetchval(
            "SELECT body->>'dispatcher_model_served' FROM console_studio_items "
            "WHERE kind='inbox_receipt' AND id=$1", str(ident),
        ) == "fixture-reported"
        assert await conn.fetchval(
            "SELECT kv_receipt->>'dispatcher_model_served' FROM inbox_items WHERE id=$1", item.id,
        ) == "fixture-reported"
        assert await conn.fetchval("SELECT count(*) FROM room_tasks") == 1
        assert not await server.run_one(jobs.INPUT)

        delegated = (await _event("d1-specialist"))[0]["event_id"]
        legacy = (await _event("legacy-only"))[0]["event_id"]
        await conn.execute("DELETE FROM console_studio_items WHERE kind='inbox_job' AND id=$1", str(legacy))
        await conn.execute("UPDATE events SET triage_status='done' WHERE id=ANY($1::bigint[])",
                           [delegated, legacy])
        monkeypatch.setattr(rapid.ci, "ci_notice", lambda row: row["id"] == delegated)

        async def specialist(_):
            return {"decision": "memory", "reason": "fixture confirmed"}

        monkeypatch.setattr(rapid.ci, "ci_result", specialist)
        job = await jobs.reserve(jobs.INPUT)
        assert job and int(job["id"]) == delegated
        await rapid.process_event(job, agent=agent)
        assert (await st.find(jobs.INPUT, str(delegated)))["state"] == "specialist"
        assert (await st.find(repo.RECEIPT, str(delegated)))["decision"] == "pending"
        await worker.tick(specialists_only=True)
        assert (await st.find(repo.RECEIPT, str(delegated)))["decision"] == "memory"
        assert not await st.find(repo.RECEIPT, str(legacy))
        cfg = await st.find("inbox", "config")
        assert [row["id"] for row in await worker._candidates(cfg, set())] == [legacy]

        await dispatch.save_decision(legacy, "memory", "fixture")
        # An import that skipped 087 while live must rejoin the same queue and mirror.
        await conn.execute("ALTER TABLE events DISABLE TRIGGER inbox_dispatch_event")
        try:
            imported = (await _event("slow-live"))[0]["event_id"]
        finally:
            await conn.execute("ALTER TABLE events ENABLE TRIGGER inbox_dispatch_event")
        assert not await st.find(jobs.INPUT, str(imported))
        assert await catchup.recover_missing_jobs() == 1
        assert await catchup.recover_missing_jobs() == 0
        concurrent = [imported, (await _event("fast-live"))[0]["event_id"]]
        slow, fast = [await inbox_repo.get("event", str(key)) for key in concurrent]
        assert slow and fast
        slow_started, fast_started = asyncio.Event(), asyncio.Event()
        calls, fences = [], {}

        class Context:
            async def event(self, event_id, budget_ms):
                return ContextResult({"thread": [{"text": "synthetic concurrent task"}]}, "ok")

        class Queue:
            queue = "agent.office"

            async def readiness_error(self):
                return None

            async def ask(self, messages, deadline_s, idem_key):
                if idem_key == f"d1-live-{fences[slow.source_ref]}-{slow.id}":
                    slow_started.set()
                    await fast_started.wait()
                else:
                    assert idem_key == f"d1-live-{fences[fast.source_ref]}-{fast.id}"
                    await slow_started.wait()
                    fast_started.set()
                calls.append(idem_key)
                return QueueResult("ok", 1, text=json.dumps({"reaction": "assign", "confidence": 0.97}),
                                   route={"queue": self.queue, "version": 1})

        real_reserve = jobs.reserve

        async def reserve(kind):
            picked = await real_reserve(kind)
            if picked and kind == jobs.INPUT:
                fences[picked["id"]] = picked["fence"]
            return picked

        async def rules():
            return OwnerRules(text="", version="test", origin="test")

        monkeypatch.setattr(jobs, "reserve", reserve)
        stop = asyncio.Event()
        runner = asyncio.create_task(run_live(Ports(Context(), Queue(), rules), stop, tmp_path / "d1-pulse"))
        try:
            async with asyncio.timeout(6):
                for key in concurrent:
                    while (await st.find(repo.RECEIPT, str(key))) is None:
                        await asyncio.sleep(0.02)
        finally:
            stop.set()
            await asyncio.wait_for(runner, 3)
        assert calls == [f"d1-live-{fences[row.source_ref]}-{row.id}" for row in (fast, slow)]
        assert set(fences) == set(map(str, concurrent)) and len(set(fences.values())) == 2
        assert await conn.fetchval("SELECT count(*) FROM room_tasks") == 3
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_owner_pause_keeps_intake_and_delivery_running_and_resumes_d1(pg_schema_reset, monkeypatch, tmp_path):
    from dashboard.console.agents_dispatcher import set_dispatcher_mode
    from server_dispatcher.context_client import ContextResult
    from server_dispatcher.decide import Ports
    from server_dispatcher.live import run_live
    from server_dispatcher.owner_rules import OwnerRules
    from server_dispatcher.queue_client import QueueResult
    from vera_shared.inbox import live_dispatcher

    url = _test_url()
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"
    stop = asyncio.Event()
    runner = None
    calls = []

    class Context:
        async def event(self, event_id, budget_ms):
            return ContextResult({"thread": [{"text": "synthetic office task"}]}, "ok")

    class Queue:
        queue = "agent.office"

        async def readiness_error(self):
            return None

        async def ask(self, messages, deadline_s, idem_key):
            calls.append(idem_key)
            return QueueResult("ok", 1, text=json.dumps({"reaction": "no_action", "confidence": 0.97}),
                               route={"queue": self.queue, "version": 1})

    async def rules():
        return OwnerRules(text="", version="test", origin="test")

    async def fallback(rows, **kw):
        return {rows[0]["id"]: {"route": "ops", "importance": 80, "brief": "synthetic fallback"}}

    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        for name in ("087_inbox_dispatch.sql", "090_inbox_items.sql", "091_inbox_items_mirror.sql"):
            sql = (migrations / name).read_text(encoding="utf8")
            await conn.execute("\n".join(line for line in sql.splitlines() if not line.startswith("\\")))
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")
        await worker.configure(True)
        assert await jobs.activate()
        monkeypatch.setattr(dispatch, "decide", fallback)
        heartbeat = tmp_path / "dispatcher-heartbeat"
        runner = asyncio.create_task(run_live(Ports(Context(), Queue(), rules), stop, heartbeat))
        async with asyncio.timeout(4):
            while not heartbeat.exists():
                await asyncio.sleep(0.02)
            await set_dispatcher_mode("paused")
            while (await live_dispatcher.read_state())["status"] != "paused":
                await asyncio.sleep(0.02)
        assert (await live_dispatcher.read_state())["status"] == "paused"
        assert not await live_dispatcher.active()
        paused = (await _event("during-owner-pause"))[0]["event_id"]
        assert await server.run_one(jobs.INPUT) and await server.run_one(jobs.DELIVERY)
        assert (await st.find(repo.RECEIPT, str(paused)))["decision"] == "action"
        assert not calls

        await set_dispatcher_mode("live")
        async with asyncio.timeout(5):
            while not await live_dispatcher.active():
                await asyncio.sleep(0.02)
            resumed = (await _event("after-owner-resume"))[0]["event_id"]
            while (receipt := await st.find(repo.RECEIPT, str(resumed))) is None:
                await asyncio.sleep(0.02)
        assert receipt["decision"] == "memory" and len(calls) == 1
        assert await conn.fetchval("SELECT count(*) FROM room_tasks") == 1
    finally:
        if runner is not None:
            stop.set()
            await asyncio.wait_for(runner, 3)
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_security_notice_live_route_to_owner_feed(pg_schema_reset, monkeypatch):
    """Письмо биржи → живой маршрут → решение → inbox_items → лента пульта; обычная почта прежним путём."""
    from dashboard.console.inbox import api, feed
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
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")
        assert await jobs.activate()

        async def model(rows, **kw):  # одна и та же модель решает оба письма
            return {rows[0]["id"]: {"route": "memory", "save": True}}

        monkeypatch.setattr(dispatch, "decide", model)
        ok = {"from": "Bybit <noreply@bybit.com>", "subject": "API settings changed"}
        plain = {"from": "GitHub <noreply@github.com>", "subject": "API token update"}
        sec_id = (await _event("sec", source="gmail", metadata_=ok))[0]["event_id"]
        plain_id = (await _event("plain", source="gmail", metadata_=plain))[0]["event_id"]
        assert await server.run_one(jobs.INPUT) and await server.run_one(jobs.INPUT)

        sec = await st.find(repo.RECEIPT, str(sec_id))
        ordinary = await st.find(repo.RECEIPT, str(plain_id))
        assert sec["security"]["action"] == "api_settings_changed" and "security" not in ordinary
        assert {k: sec[k] for k in ("decision", "reaction")} == {k: ordinary[k] for k in ("decision", "reaction")}

        mirror = {i.source_ref: i for i in await inbox_repo.recent(limit=50)}
        assert (mirror[str(sec_id)].kind, mirror[str(sec_id)].reaction) == ("security", "security_alert")
        assert (mirror[str(plain_id)].kind, mirror[str(plain_id)].reaction) == ("message", "no_action")

        # То, что читает экран: строка ленты с пометкой; у обычного письма её нет.
        rows = {r["id"]: r for r in (await feed.inbox("gmail", "", "", ""))["items"]}
        assert rows[str(sec_id)]["security"] == {"system": "bybit", "action": "api_settings_changed",
                                                 "hint": False, "expected": False}
        assert "security" not in rows[str(plain_id)]

        # «Это ожидаемо»: действие и закрытие из письма; лента гаснет; повторная запись документа не откатывает.
        assert (await api.mark_expected(sec_id))["owner_action_id"]
        assert (await api.mark_expected(sec_id))["owner_action_id"]
        assert await conn.fetchval("SELECT count(*) FROM owner_actions") == 1
        await st.put(repo.RECEIPT, str(sec_id), {**await st.find(repo.RECEIPT, str(sec_id)), "touched": True})
        after = await inbox_repo.get("event", str(sec_id))
        assert (after.reaction, after.decided_by) == ("expected", "owner:owner")
        rows = {r["id"]: r for r in (await feed.inbox("gmail", "", "", ""))["items"]}
        assert rows[str(sec_id)]["security"]["expected"] is True
        # Откат и повторный накат 092 не возвращают закрытую тревогу: журнал вернулся с теми же id.
        for folder, name in (("infra/rollback", "092_owner_actions_down.sql"), ("infra/migrations", "092_owner_actions.sql")):
            body = (migrations.parent.parent / folder / name).read_text(encoding="utf8")
            await conn.execute("\n".join(x for x in body.splitlines() if not x.startswith("\\")))
        rows = {r["id"]: r for r in (await feed.inbox("gmail", "", "", ""))["items"]}
        assert rows[str(sec_id)]["security"]["expected"] is True
        assert await owner_actions.recent() and "security" not in str(await owner_actions.recent())
    finally:
        await conn.execute("""
            DROP TRIGGER IF EXISTS inbox_dispatch_event ON events;
            DROP TRIGGER IF EXISTS inbox_dispatch_task ON room_task_events;
            DROP FUNCTION IF EXISTS inbox_dispatch_enqueue();
        """)
        await conn.close()
        await close_engine()

@pytest.mark.asyncio
@pytest.mark.parametrize("inbox_store", ["kv", "tables"])
async def test_legacy_answer_after_d1_cutover(pg_schema_reset, monkeypatch, inbox_store):
    """A legacy batch is already at the model when D1 takes ownership."""
    from dashboard.console.inbox import rapid
    from vera_shared.inbox import live_dispatcher

    url = _test_url()
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("INBOX_STORE", inbox_store)
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    migrations = Path(__file__).resolve().parents[2] / "infra/migrations"
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        for name in ("087_inbox_dispatch.sql", "090_inbox_items.sql", "091_inbox_items_mirror.sql"):
            sql = (migrations / name).read_text(encoding="utf8")
            await conn.execute("\n".join(line for line in sql.splitlines() if not line.startswith("\\")))
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")
        await worker.configure(True)
        assert await jobs.activate()
        first = (await _event("legacy-late", triage_metadata={"needs_action": True}))[0]["event_id"]
        await conn.execute("UPDATE events SET triage_status='done' WHERE id=$1", first)
        cfg = await st.find("inbox", "config")
        await st.put("inbox", "config", {**cfg, "fast_dispatch": False})
        entered, resume = asyncio.Event(), asyncio.Event()

        async def delayed(rows, job):
            assert [r["id"] for r in rows] == [first]
            entered.set()
            await resume.wait()
            return {first: {"route": "ops", "brief": "stale result"}}

        async def live(row, budget):
            return {"route": "memory" if row["id"] == first else "ops"}

        monkeypatch.setattr(dispatch, "decide", delayed)
        old = asyncio.create_task(worker.tick())
        try:
            await asyncio.wait_for(entered.wait(), 4)
            monkeypatch.setenv("DISPATCHER_MODE", "live")
            assert await jobs.activate()
            pulse = {"mode": "live", "status": "ok", "checked_at": utc_naive_now().isoformat()}
            await st.put(live_dispatcher.KIND, live_dispatcher.KEY, pulse)
            await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=live, target_s=60)
            receipt = await st.find(repo.RECEIPT, str(first))
            assert receipt["decision"] == "memory"
        finally:
            resume.set()
            assert await old == 2
        assert await st.find(repo.RECEIPT, str(first)) == receipt
        assert await conn.fetchval("SELECT count(*) FROM room_tasks") == 0
        assert await conn.fetchval("SELECT count(*) FROM room_messages") == 0
        second = (await _event("after-cutover"))[0]["event_id"]
        await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=live, target_s=60)
        assert (await st.find(repo.RECEIPT, str(second)))["task_id"] == f"vera-inbox-{second}"
        assert await conn.fetchval("SELECT count(*) FROM room_tasks") == 1
    finally:
        await conn.close()
        await close_engine()
