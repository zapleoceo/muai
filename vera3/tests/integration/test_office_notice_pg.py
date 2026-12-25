"""PostgreSQL-only closure outbox contract. All tables live in an isolated temporary schema."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio
from bot_telegram import office_followup
from bot_telegram import office_notice_worker as w
from room_rpc_kit import enrolled_instance
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.db import engine as db_engine
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room import office_notice as n
from vera_shared.room import office_room_permit as rp
from vera_shared.room.office_room_attestation import ID_PREFIX, PREFIX

MIGRATION = Path(__file__).resolve().parents[2] / "infra/migrations/065_office_notice.sql"
MIGRATION_ROOM = MIGRATION.with_name("066_office_notice_room_permits.sql")
URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not (os.getenv("RUN_INTEGRATION_TESTS") or os.getenv("TEST_DATABASE_URL")),
    reason="requires isolated PostgreSQL")]


@pytest_asyncio.fixture
async def db(monkeypatch):
    schema = "notice_" + uuid.uuid4().hex
    c = await asyncpg.connect(URL.replace("postgresql+asyncpg:", "postgresql:", 1))
    await c.execute(f"CREATE SCHEMA {schema}; SET search_path TO {schema}")
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def session():
        async with factory.begin() as s:
            yield s

    monkeypatch.setattr(db_engine, "AsyncSessionLocal", factory)
    monkeypatch.setattr(n, "get_session", session)
    monkeypatch.setattr(rp, "get_session", session)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(RoomLeaseInstanceRow.__table__.create)
        await c.execute("""
            CREATE TABLE room_task_events(id bigserial primary key, at timestamp default
                (now() at time zone 'UTC'), room text default 'main', task_id text,
                kind text default 'done', data jsonb default '{}');
            CREATE TABLE room_tasks(room text default 'main', task_id text, title text default 'QA',
                status text default 'done', refs jsonb default '[]',
                project text, personal boolean);
            CREATE TABLE voice_command_queue(task_id text);
            CREATE TABLE inbox_items(id bigserial, source_kind text, source_ref text, task_id text);
            CREATE TABLE office_mail_items(task_ids jsonb, event_id bigint);
            CREATE TABLE events(id bigint,source text,source_event_id text,account text,
                                metadata jsonb,triage_status text);
            CREATE TABLE room_messages(id bigserial primary key, created_at timestamp default
                (now() at time zone 'UTC'), room text default 'main', task_id text, message_id text,
                from_agent text, to_agent text, status text default 'request', body text,
                in_reply_to text, UNIQUE(room,message_id));
            CREATE TABLE console_studio_items(kind text, id text, body jsonb, updated_at timestamp);
            INSERT INTO room_tasks(task_id) VALUES('before');
            INSERT INTO room_task_events(task_id) VALUES('before');
        """)
        await c.execute(MIGRATION.read_text())
        await c.execute(MIGRATION_ROOM.read_text())
        yield c
    finally:
        await engine.dispose()
        await c.execute(f"DROP SCHEMA {schema} CASCADE")
        await c.close()


async def _add(c, task="sample"):
    await c.execute("INSERT INTO room_tasks(task_id) VALUES($1)", task)
    return await c.fetchval("INSERT INTO room_task_events(task_id) VALUES($1) RETURNING id", task)


async def _manage(e, action="allow", **kw):
    return await n.manage_notice(**({"agent": "dot", "task_id": "sample", "event_id": e,
                                     "action": action, "result": "Виправлено", "check": "Відкрити",
                                     "start": "невідомо", "spent": "невідомо"} | kw))


async def test_done_requires_explicit_permit_and_retires_previous_automatic_reports(db):
    event = await _add(db)
    cut = datetime.now(UTC) - timedelta(days=2)
    send = AsyncMock(return_value=123)
    assert not await w.send_next_notice(send, cut)
    await db.execute("UPDATE office_notice SET state='ready',body='legacy' WHERE event_id=$1", event)
    assert not await w.send_next_notice(send, cut)
    send.assert_not_awaited()
    row = await db.fetchrow("SELECT state,body,attempts FROM office_notice WHERE event_id=$1", event)
    assert tuple(row) == ("pending", None, 0)
    await db.execute("""UPDATE room_task_events SET data='{"owner_result":"Виправлено"}';
        INSERT INTO events VALUES (7,'gmail','abcdef1234567890','owner@example.invalid','{}','done');
        INSERT INTO office_mail_items VALUES ('["sample"]',7)""")
    with pytest.raises(ValueError, match="exact owner_result"):
        await _manage(event, result="Подмена текста")
    await _manage(event)
    results = await asyncio.gather(w.send_next_notice(send, cut), w.send_next_notice(send, cut))
    assert sorted(results) == [False, True]
    send.assert_awaited_once()
    number = await db.fetchval("SELECT min(id) FROM room_task_events WHERE task_id='sample' AND room='main'")
    assert f'<a href="https://my.zapleo.com/#task:main:sample">№{number}</a>' in send.await_args.args[0]
    for part in send.await_args.args:
        assert "Карточка задачи" not in part
        assert "https://my.zapleo.com/#task:main:sample" in part and "Виправлено" in part
        assert "https://mail.google.com/mail/?authuser=owner%40example.invalid#all/abcdef1234567890" in part
        assert "Відкрити" not in part and "невідомо" not in part
    assert await db.fetchval("SELECT body FROM office_notice WHERE event_id=$1", event) == "✅ Виправлено"


async def test_future_ordinary_only_and_rollback(db):
    assert not await db.fetch("SELECT * FROM office_notice")
    await _add(db, "help-fixture")
    await db.execute("INSERT INTO voice_command_queue VALUES('voice')")
    await _add(db, "voice")
    await db.execute("""INSERT INTO room_tasks(task_id, refs) VALUES('ref','[{"kind":"voice_event"}]');
        INSERT INTO room_task_events(task_id) VALUES('ref');
        INSERT INTO room_tasks(task_id) VALUES('attested');
        INSERT INTO room_task_events(task_id,data) VALUES('attested','{"receipt_id":"42"}');
        INSERT INTO room_task_events(room,task_id) VALUES('elsewhere','before')""")
    tr = db.transaction()
    await tr.start()
    await _add(db, "rolled")
    await tr.rollback()
    assert not await db.fetch("SELECT * FROM office_notice")
    assert (await _manage(1))["state"] == "not_queued"


async def test_permit_hold_single_reservation_and_terminal_receipt(db):
    e = await _add(db)
    cut = datetime.now(UTC) - timedelta(seconds=30)
    with pytest.raises(ValueError):
        await _manage(e, agent="other")
    with pytest.raises(ValueError):
        await _manage(e, result=" ")
    assert (await _manage(e, "status"))["state"] == "pending"
    assert (await _manage(e))["state"] == "ready"
    with pytest.raises(ValueError):
        await _manage(e, result="changed")
    await _manage(e, "hold")
    assert await n.claim_notice(cut) is None
    await _manage(e)
    await db.execute("UPDATE office_notice SET permit_until=now()-interval '1 minute'")
    assert await n.claim_notice(cut) is None
    await _manage(e)
    assert await n.claim_notice(datetime.now(UTC) + timedelta(minutes=1)) is None
    found = await asyncio.gather(n.claim_notice(cut), n.claim_notice(cut))
    assert sum(x is not None for x in found) == 1
    await n.settle_notice(e, "sent", 321)
    async with n.get_session() as session:
        assert await office_followup._notice(session, 321) == "sample"
        assert await office_followup._notice(session, 322) is None
    assert await _manage(e) == {"state": "sent", "message_id": 321}
    await db.execute("INSERT INTO room_task_events(task_id) VALUES('sample')")
    assert await db.fetchval("SELECT count(*) FROM office_notice") == 1
    assert await n.claim_notice(cut) is None


@pytest.mark.parametrize(("response","expected"), [(234,"sent"),(False,"unknown"),(None,"unknown"),
                                                     (TimeoutError(),"unknown"),
                                                     (ConnectionRefusedError(),"rejected")])
async def test_worker_receipt_and_failures(db,response,expected):
    e = await _add(db)
    await _manage(e)
    send = AsyncMock(side_effect=response if isinstance(response, Exception) else None,
                     return_value=response)
    cut = datetime.now(UTC) - timedelta(seconds=30)
    assert await w.send_next_notice(send,cut)
    assert (await _manage(e,"status"))["state"] == expected
    assert not await w.send_next_notice(send,cut)
    assert send.await_count == 1


async def test_cutover_bounds(db,monkeypatch):
    monkeypatch.delenv("OFFICE_NOTICE_CUTOVER_UTC", raising=False)
    assert w.notice_cutover() is None
    monkeypatch.setenv("OFFICE_NOTICE_CUTOVER_UTC", "2025-05-05T00:00:00")
    with pytest.raises(ValueError):
        w.notice_cutover()
    monkeypatch.setenv("OFFICE_NOTICE_CUTOVER_UTC", "2025-05-05T00:00:00Z")
    assert w.notice_cutover().tzinfo is not None
    with pytest.raises(ValueError):
        await n.claim_notice(datetime(2025, 5, 5))
    with pytest.raises(ValueError):
        await n.settle_notice(1,"sent",False)


async def test_definite_rejection_limit_and_missing_schema(db):
    e = await _add(db)
    cut = datetime.now(UTC) - timedelta(seconds=10)
    for _ in range(3):
        await _manage(e)
        assert await n.claim_notice(cut)
        await n.settle_notice(e, "rejected")
    with pytest.raises(ValueError, match="limit"):
        await _manage(e)
    await db.execute("DROP TABLE office_notice")
    assert (await _manage(e))["state"] == "migration_required"


async def test_event_first_flush_and_late_voice_metadata(db):
    await db.execute("INSERT INTO room_tasks(task_id,status) VALUES('sample','in_progress')")
    async with db.transaction():
        e = await db.fetchval("INSERT INTO room_task_events(task_id) VALUES('sample') RETURNING id")
        await db.execute("UPDATE room_tasks SET status='done' WHERE task_id='sample'")
    assert (await _manage(e))["state"] == "ready"
    await db.execute("UPDATE room_tasks SET refs=$1::jsonb WHERE task_id='sample'",
                     '[{"kind":"voice_command"}]')
    assert await n.claim_notice(datetime.now(UTC) - timedelta(seconds=10)) is None


@pytest.fixture
def active_permits(monkeypatch):
    cut = datetime.now(UTC) - timedelta(seconds=30)
    monkeypatch.setenv("OFFICE_NOTICE_CUTOVER_UTC", cut.isoformat())
    monkeypatch.setenv("OFFICE_NOTICE_ROOM_PERMITS", "1")
    return cut


async def _permit(event, *, task="sample", actor="dot", key="verifyroom", attempt=1,
                  verified=None, deadline=None, result="Виправлено"):
    verify = verified or datetime.now(UTC)
    expiry = deadline or verify + timedelta(minutes=3)
    message_id = f"{ID_PREFIX}{event}-{attempt}-{key}"
    body = PREFIX + json.dumps({"result": result, "check": "Відкрити", "start": "невідомо",
                                "spent": "невідомо", "verified_at": verify.isoformat(),
                                "allow_until": expiry.isoformat()})
    return await rp.stage_room_permit(agent=actor, task_id=task, message_id=message_id, body=body)


async def test_private_entry_no_shared_rows_and_single_receipt(db, active_permits, monkeypatch):
    e = await _add(db)
    monkeypatch.delenv("OFFICE_NOTICE_ROOM_PERMITS", raising=False)
    with pytest.raises(ValueError, match="disabled"):
        await _permit(e)
    assert await db.fetchval("SELECT count(*) FROM office_notice_permits") == 0
    monkeypatch.setenv("OFFICE_NOTICE_ROOM_PERMITS", "1")
    now = datetime.now(UTC)
    approvals = await asyncio.gather(_permit(e, verified=now), _permit(e, verified=now))
    assert sum(result["deduped"] for result in approvals) == 1
    assert await db.fetchval("SELECT count(*) FROM room_messages") == 0
    assert await db.fetchval("SELECT count(*) FROM office_notice_permits") == 1
    send = AsyncMock(return_value=1234)
    results = await asyncio.gather(w.send_next_notice(send, active_permits),
                                   w.send_next_notice(send, active_permits))
    assert results.count(True) == 1
    assert not await w.send_next_notice(send, active_permits)
    send.assert_awaited_once()
    assert await n.notice_status("sample") == {
        "event_id": e, "state": "sent", "attempts": 1, "message_id": 1234}
    completed_retry = await _permit(e, verified=now)
    assert completed_retry == {"event_id": e, "state": "sent", "deduped": True}


@pytest.mark.parametrize("invalid", ["actor", "task", "event", "attempt", "future_verify",
                                     "expiry", "far_expiry", "cut", "voice", "receipt",
                                     "unclosed", "attestation", "missing_migration"])
async def test_private_entry_rejects_untrusted_or_noneligible(db, active_permits, monkeypatch, invalid):
    e = await _add(db)
    now = datetime.now(UTC)
    opts = {
        "actor": {"actor": "claude"}, "task": {"task": "wrong"},
        "attempt": {"attempt": 2}, "future_verify": {"verified": now + timedelta(minutes=1)},
        "expiry": {"deadline": now - timedelta(seconds=1)},
        "far_expiry": {"deadline": now + timedelta(hours=1)},
    }.get(invalid, {})
    if invalid == "cut":
        monkeypatch.setenv("OFFICE_NOTICE_CUTOVER_UTC", now.isoformat())
    elif invalid == "voice":
        await db.execute("INSERT INTO voice_command_queue VALUES ('sample')")
    elif invalid == "receipt":
        await db.execute("UPDATE room_task_events SET data=$2::jsonb WHERE id=$1", e,
                         json.dumps({"receipt_id": "123"}))
    elif invalid == "unclosed":
        await db.execute("UPDATE room_tasks SET status='in_progress' WHERE task_id='sample'")
    elif invalid == "attestation":
        await db.execute("INSERT INTO room_task_events(task_id,kind) VALUES ('sample','delegated_attestation')")
    elif invalid == "missing_migration":
        await db.execute("DROP TABLE office_notice_permits")
    with pytest.raises(ValueError):
        await _permit(e + int(invalid == "event"), **opts)
    assert await n.claim_notice(active_permits) is None
    assert await db.fetchval("SELECT count(*) FROM room_messages") == 0


async def test_hold_revokes_known_permit_and_disallows_prehold_request(db, active_permits):
    e = await _add(db)
    verified = datetime.now(UTC)
    await _permit(e, verified=verified)
    await _manage(e, "hold")
    retry = await _permit(e, verified=verified)
    assert retry["state"] == "pending" and retry["deduped"]
    with pytest.raises(ValueError, match="newer hold"):
        await _permit(e, verified=verified, key="newkeyoldverification")
    assert await n.claim_notice(active_permits) is None
    with pytest.raises(ValueError, match="different payload"):
        await _permit(e, verified=verified, result="Другий текст")
    await _permit(e, key="freshverification")
    assert await n.claim_notice(active_permits) is not None


async def test_expired_approval_keeps_report_immutable_and_unknown_never_retries(db, active_permits):
    e = await _add(db)
    await _permit(e)
    await db.execute("UPDATE office_notice SET permit_until=now()-interval '1 second'")
    assert await n.claim_notice(active_permits) is None
    with pytest.raises(ValueError, match="immutable"):
        await _permit(e, key="modifiedresult", result="Не той результат")
    await _permit(e, key="renewedpermit")
    assert await n.claim_notice(active_permits) is not None
    await n.settle_notice(e, "rejected")
    with pytest.raises(ValueError, match="wrong attempt"):
        await _permit(e, key="wrongattempt")
    await _permit(e, key="renewedpermit", attempt=2)
    assert await n.claim_notice(active_permits) is not None
    await n.settle_notice(e, "unknown")
    with pytest.raises(ValueError, match="not eligible"):
        await _permit(e, key="renewedpermit", attempt=3)
    assert await n.claim_notice(active_permits) is None


async def test_late_attestation_never_claimed_even_after_ordinary_permit(db, active_permits):
    e = await _add(db)
    await _permit(e)
    await db.execute("INSERT INTO room_task_events(task_id,kind) VALUES ('sample','delegated_attestation')")
    assert await n.claim_notice(active_permits) is None


@pytest.mark.parametrize("marker", ["receipt_id", "attestation_event_id"])
async def test_late_receipt_marker_never_claimed(db, active_permits, marker):
    e = await _add(db)
    await _permit(e)
    await db.execute("UPDATE room_task_events SET data=$2::jsonb WHERE id=$1", e,
                     json.dumps({marker: "17"}))
    send = AsyncMock(return_value=42)
    assert not await w.send_next_notice(send, active_permits)
    send.assert_not_awaited()


async def test_mcp_http_private_command_never_emits_room_message(db, active_permits, monkeypatch):
    from secrets import token_hex

    import httpx
    from vera_mcp import room_tools
    from vera_mcp.server import build_app

    dot, other = token_hex(24), token_hex(24)
    monkeypatch.setenv("ROOM_TOKENS", f"dot:{dot},claude:{other}")
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.setenv("MCP_TOKENS", "")
    monkeypatch.setenv("MCP_EVENTS_DELIVERY", "0")
    e = await _add(db)
    now = datetime.now(UTC)
    private_text = "Приватний контрольний текст"
    args = {"task_id": "sample", "to": "office-closure-sender", "status": "request",
            "message_id": f"{ID_PREFIX}{e}-1-verifyhttp",
            "body": PREFIX + json.dumps({"result": private_text, "check": "Відкрити",
                    "start": "невідомо", "spent": "невідомо", "verified_at": now.isoformat(),
                    "allow_until": (now + timedelta(minutes=3)).isoformat()})}
    unexpected_post = AsyncMock(side_effect=AssertionError("public Room post called"))
    monkeypatch.setattr(room_tools.messages, "post_message", unexpected_post)
    notifications = []

    def notify(*params):
        notifications.append(params[-1])

    await db.add_listener("room_messages", notify)
    try:
        app = build_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
        ):
            # This private notification test uses only Room tables and never takes a task.
            actors = {tok: await enrolled_instance(client, tok, report=False) for tok in (dot, other)}

            async def call(token, arguments):
                arguments = {**arguments, "instance": actors[token]}
                headers = {"Accept": "application/json, text/event-stream",
                           "Authorization": f"Bearer {token}"}
                response = await client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "room_post", "arguments": arguments}})
                assert response.status_code == 200
                assert private_text not in response.text
                return response.json()["result"]

            assert (await call(other, args))["isError"]
            for malformed in (args["body"], "quoted: " + args["body"], args["body"].lower()):
                assert (await call(dot, {"task_id": "sample", "body": malformed}))["isError"]
            first = await call(dot, args)
            assert first["structuredContent"]["private_permit"]["state"] == "ready"
            assert "message" not in first["structuredContent"]
            assert (await call(dot, args))["structuredContent"]["deduped"]
            assert (await call(dot, args | {"body": "invalid"}))["isError"]
        assert await db.fetchval("SELECT count(*) FROM room_messages") == 0
        assert await db.fetchval("SELECT count(*) FROM office_notice_permits") == 1
        assert private_text in await db.fetchval("SELECT body FROM office_notice WHERE event_id=$1", e)
        await db.execute("SELECT 1")
        unexpected_post.assert_not_awaited()
        assert not notifications
    finally:
        await db.remove_listener("room_messages", notify)
