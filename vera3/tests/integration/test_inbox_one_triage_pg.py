"""PostgreSQL: a decision exists only together with its row in inbox_items, and the parity check sees a gap."""
from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.inbox import jobs, mirror, rapid, repo, store, worker
from dashboard.console.studio_team import state as st
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.inbox.parity import mismatches
from vera_shared.ingest import insert_events
from vera_shared.timeutil import utc_naive_now

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url


async def _event(key: str) -> int:
    now = utc_naive_now()
    return (await insert_events([{
        "source": "telegram", "source_event_id": key, "account": "fixture", "project": "personal",
        "content_text": "synthetic", "occurred_at": now, "received_at": now,
        "triage_status": "pending"}]))[0]["event_id"]


@pytest.mark.asyncio
async def test_inbox_items_is_the_truth_and_gaps_are_visible(pg_schema_reset, monkeypatch):
    url = _test_url()
    monkeypatch.setenv("OFFICE_ROOM", "one-triage-test")
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    monkeypatch.delenv("INBOX_STORE", raising=False)
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))

    async def agent(row, budget):
        return {"route": "memory"}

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
    finally:
        await conn.execute("""
            DROP TRIGGER IF EXISTS inbox_dispatch_event ON events;
            DROP TRIGGER IF EXISTS inbox_dispatch_task ON room_task_events;
            DROP FUNCTION IF EXISTS inbox_dispatch_enqueue();
        """)
        await conn.close()
        await close_engine()
