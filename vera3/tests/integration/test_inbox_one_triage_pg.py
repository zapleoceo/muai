"""PostgreSQL: a decision exists only together with its row in inbox_items, and the parity check sees a gap."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio
from ci_mail_kit import MAILBOX as CI_MAILBOX
from ci_mail_kit import RUN, ci_letter
from dashboard.console.inbox import (
    mark_read_later,
    mark_read_permit,
    marks,
    mirror,
    worker,
)
from dashboard.console.studio_team import state as st
from gmail_letter import MAILBOX, letter
from office_mail_fake import FakeGithub, run_body
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox import receipt_store as store
from vera_shared.inbox.parity import mismatches
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.inbox.runtime_rapid.mark_read_timing import stamp
from vera_shared.inbox.wake import MEDIA, TRIAGE, wake
from vera_shared.ingest import insert_events
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.ingest.gmail_mark_read import MarkRead
from vera_shared.office.mail_intake import ci_service
from vera_shared.timeutil import utc_naive_now

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url


async def _event(key: str, **changes) -> int:
    now = utc_naive_now()
    return (await insert_events([{
        "source": "telegram", "source_event_id": key, "account": "fixture", "project": "personal",
        "content_text": "synthetic", "occurred_at": now, "received_at": now,
        "triage_status": "pending", **changes}]))[0]["event_id"]


@pytest_asyncio.fixture
async def one_triage(pg_schema_reset, monkeypatch):
    """The real inbox triggers over an empty schema; yields a raw connection."""
    url = _test_url()
    monkeypatch.setenv("OFFICE_ROOM", "one-triage-test")
    monkeypatch.delenv("INBOX_STORE", raising=False)
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        for name in ("087_inbox_dispatch.sql", "090_inbox_items.sql", "091_inbox_items_mirror.sql"):
            sql = (MIGRATIONS / name).read_text(encoding="utf8")
            await conn.execute("\n".join(x for x in sql.splitlines() if not x.startswith("\\")))
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")  # 124
        await worker.configure(True)
        assert await jobs.activate()
        yield conn
    finally:
        await conn.execute("""
            DROP TRIGGER IF EXISTS inbox_dispatch_event ON events;
            DROP TRIGGER IF EXISTS inbox_dispatch_task ON room_task_events;
            DROP FUNCTION IF EXISTS inbox_dispatch_enqueue();
        """)
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_inbox_items_is_the_truth_and_gaps_are_visible(one_triage):
    conn = one_triage

    async def agent(row, budget):
        return {"route": "memory"}

    good = await _event("good")
    await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=agent)
    assert await conn.fetchval(
        "SELECT kv_receipt->>'decision' FROM inbox_items WHERE source_ref=$1", str(good)) == "memory"
    assert await mismatches() == (0, [])
    assert await mirror.compare() == 0

    bad = await _event("bad")
    ticket = await jobs.reserve(jobs.INPUT)
    await conn.execute("ALTER TABLE console_studio_items DISABLE TRIGGER USER")
    with pytest.raises(store.MirrorGap):
        await rapid.process_event(ticket, agent=agent)
    assert not await st.find(repo.RECEIPT, str(bad))
    await conn.execute("""UPDATE console_studio_items SET body = body || '{"decision":"noise"}'::jsonb
                          WHERE kind='inbox_receipt' AND id=$1""", str(good))
    assert await mismatches() == (1, [f"inbox_receipt:{good}"])
    assert await mirror.compare() == 1
    assert (await st.find("inbox", "parity"))["mismatches"] == 1


@pytest.mark.asyncio
async def test_mark_read_permit_reads_the_real_decision(one_triage, monkeypatch):
    """A decision made by the dispatcher is admitted; the owner's later one withdraws the permit."""
    monkeypatch.setenv("GMAIL_MARK_READ", "dry_run")
    row, _ = letter()
    ident = await _event(event_key(MAILBOX, "abc123"), source="gmail", account=MAILBOX,
                         content_text=row["content"], metadata=row["meta"], triage_status="done",
                         importance=10, triage_metadata=row["triage"])

    async def agent(row, budget):
        return {"route": "noise", "reaction": "noise", "importance": 10}

    await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=agent)
    receipt = await st.find(repo.RECEIPT, str(ident))
    asked = MarkRead(event_id=ident, message_id="abc123", account=MAILBOX,
                     decision=stamp(receipt))
    assert await mark_read_permit.refusal(asked) is None, (receipt, await marks.marks([ident]))
    await one_triage.execute("""UPDATE inbox_items SET reaction='needs_owner',
        kv_receipt = kv_receipt - 'dispatcher_reaction' WHERE source_ref=$1""", str(ident))
    assert await mark_read_permit.refusal(asked) == "decision_changed"


@pytest.mark.asyncio
async def test_mark_read_permit_after_a_checked_ci_failure(one_triage, monkeypatch):
    """The mirror shows a linked failure as `assign`; the owner's reaction still withdraws the permit."""
    monkeypatch.setenv("GMAIL_MARK_READ", "dry_run")
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", CI_MAILBOX)
    github, bound = FakeGithub(), []
    github.runs[RUN] = {**run_body(RUN), "event": "push", "head_branch": "master"}
    await ci_service.run_once(github.transport())
    row, _ = ci_letter()
    ident = await _event(event_key(CI_MAILBOX, "abc123"), source="gmail", account=CI_MAILBOX,
                         content_text=row["content"], metadata=row["meta"], triage_status="done",
                         importance=80, triage_metadata=row["triage"])
    await rapid.process_event(await jobs.reserve(jobs.INPUT))

    async def refusal():
        receipt = await st.find(repo.RECEIPT, str(ident))
        return await mark_read_permit.refusal(MarkRead(
            event_id=ident, message_id="abc123", account=CI_MAILBOX,
            decision=stamp(receipt)))

    assert await refusal() == "not_admitted"  # still pending
    await ci_service.run_once(github.transport(), on_bound=bound.append)
    assert bound == [ident] and (await marks.marks([ident]))[ident]["reaction"] == "assign"
    assert await refusal() is None  # the card is open and nobody has it: the failure is in the Office
    assert set(await mark_read_later._unanswered()) == {ident}
    await one_triage.execute("UPDATE room_tasks SET waiting_decision_owner='owner'")
    assert await refusal() == "not_admitted"  # the owner has to decide on the card
    await one_triage.execute("UPDATE room_tasks SET waiting_decision_owner=NULL")
    assert await refusal() is None
    await one_triage.execute("""INSERT INTO mcp_audit (client, tool, target_kind, target_id, status, args)
        VALUES ('t', 'mark_read', 'gmail_mark_read', $1::bigint, 'applied', '{"result": "would_mark"}')""", ident)
    assert not await mark_read_later._unanswered()
    await one_triage.execute(
        "UPDATE inbox_items SET reaction='needs_owner' WHERE source_ref=$1", str(ident))
    assert await refusal() == "decision_changed"


@pytest.mark.asyncio
async def test_recognized_photo_reaches_the_dispatcher_at_once(one_triage):
    """The wake-up works with the real mirror trigger and the real queue order."""
    seen = []

    async def agent(row, budget):
        seen.append(row["content"])
        return {"route": "memory"}

    ident = await _event("photo", content_text="[photo]", triage_status="media_pending",
                         metadata={"media_kind": "photo"})
    await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=agent)
    assert await jobs.reserve(jobs.INPUT) is None and not seen
    await one_triage.execute(
        "UPDATE events SET content_text='bill', triage_status='pending' WHERE id=$1", ident)
    assert await wake(ident, MEDIA) is True
    await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=agent)
    assert seen == ["bill"]
    assert await one_triage.fetchval(
        "SELECT kv_receipt->>'decision' FROM inbox_items WHERE source_ref=$1", str(ident)) == "memory"
    assert await mismatches() == (0, [])


@pytest.mark.asyncio
async def test_finished_triage_reaches_the_dispatcher_at_once(one_triage):
    ident = await _event("early", project=None)
    agent = AsyncMock(return_value={"route": "memory"})
    await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=agent)
    assert await jobs.reserve(jobs.INPUT) is None and not agent.await_count
    await one_triage.execute(
        "UPDATE events SET triage_status='done', project='personal' WHERE id=$1", ident)
    assert await wake(ident, TRIAGE) is True
    await rapid.process_event(await jobs.reserve(jobs.INPUT), agent=agent)
    assert agent.await_count == 1
    assert await one_triage.fetchval(
        "SELECT kv_receipt->>'decision' FROM inbox_items WHERE source_ref=$1", str(ident)) == "memory"
    assert await mismatches() == (0, [])
