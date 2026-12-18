"""PostgreSQL: миграции 090–091 — перенос KV, зеркало каждой записи, счётчики, экран в обоих режимах."""
from __future__ import annotations

import os
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.inbox import feed, store
from dashboard.console.studio_team import state as st
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.inbox import repo as inbox_repo
from vera_shared.ingest import insert_events
from vera_shared.timeutil import utc_naive_now

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"


def _sql(name: str) -> str:
    # psql-команды (\set) asyncpg не понимает; остальное — тот же файл, что катится на прод.
    text = (MIGRATIONS / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    target = make_url(url)
    assert target.host in ("localhost", "127.0.0.1")
    return url


async def _events(n: int) -> list[int]:
    now = utc_naive_now()
    rows = await insert_events([
        {"source": "telegram", "source_event_id": f"i1-{k}", "account": "fixture",
         "content_text": "synthetic", "occurred_at": now, "received_at": now, "triage_status": "done",
         "triage_metadata": {"needs_action": True}, "importance": 50}
        for k in range(n)])
    return [r["event_id"] for r in rows]


@pytest.mark.asyncio
async def test_migration_mirror_and_parity(pg_schema_reset, monkeypatch):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        e1, e2, e3, e4 = await _events(4)
        # Документы, накопленные до миграции.
        await st.put("inbox_receipt", str(e1), {"decision": "noise", "reason": "Рассылка", "task_id": None,
                                                "at": "2026-12-01T10:00:00+00:00", "decision_ms": 900,
                                                "late": False, "reaction": "noise"})
        await st.put("inbox_job", str(e1), {"state": "decided", "at": "2026-12-01T10:00:00"})
        await st.put("inbox_job", str(e2), {"state": "queued", "at": "2026-12-01T10:00:00", "due": "x"})
        await st.put("inbox_receipt", "studio-abc", {"decision": "action", "task_id": "studio-abc",
                                                     "reason": "Прямое поручение", "fingerprint": "f"})

        await conn.execute(_sql("090_inbox_items.sql"))
        await conn.execute(_sql("091_inbox_items_mirror.sql"))
        await conn.execute(_sql("090_inbox_items.sql"))
        await conn.execute(_sql("091_inbox_items_mirror.sql"))

        first = await conn.fetchrow("SELECT * FROM inbox_items WHERE source_kind='event' AND source_ref=$1",
                                    str(e1))
        assert (first["source"], first["account"]) == ("telegram", "fixture")
        assert (first["status"], first["decision"], first["reaction"], first["job_state"]) == (
            "decided", "noise", "no_action", "decided")
        assert (first["decision_ms"], first["sla_state"]) == (900, "in_time")
        assert first["decided_at"] is not None and first["decided_by"] == "kv:receipt"
        queued = await conn.fetchrow("SELECT status, kv_job FROM inbox_items WHERE source_ref=$1", str(e2))
        assert queued["status"] == "new" and "due" not in queued["kv_job"]
        studio = await conn.fetchrow("SELECT * FROM inbox_items WHERE source_ref='studio-abc'")
        assert (studio["source_kind"], studio["decided_by"], studio["kind"]) == ("system", "owner:studio", None)

        # Каждая новая запись KV зеркалится в той же транзакции: и через ORM, и сырым SQL.
        await st.put("inbox_job", str(e3), {"state": "queued", "fence": "f1", "at": "2026-12-01T10:00:00"})
        assert await conn.fetchval("SELECT status FROM inbox_items WHERE source_ref=$1", str(e3)) == "deciding"
        await st.put("inbox_receipt", str(e3), {"decision": "pending", "reason": "Передано", "task_id": None,
                                                "reaction": "media", "decision_ms": 16000, "late": True})
        row = await conn.fetchrow("SELECT status, kind, sla_state, decided_at FROM inbox_items WHERE source_ref=$1",
                                  str(e3))
        assert tuple(row) == ("deciding", "media", "late", None)
        await conn.execute("""UPDATE console_studio_items SET body = body || '{"decision":"action","task_id":"t-1",
                              "reaction":"reply"}'::jsonb WHERE kind='inbox_receipt' AND id=$1""", str(e3))
        row = await conn.fetchrow("SELECT status, reaction, task_id FROM inbox_items WHERE source_ref=$1", str(e3))
        assert tuple(row) == ("decided", "reply_needed", "t-1")
        await st.put("inbox_job", str(e4), {"state": "excluded", "at": "2026-12-01T10:00:00"})
        assert await conn.fetchval("SELECT status FROM inbox_items WHERE source_ref=$1", str(e4)) == "closed"

        assert await inbox_repo.parity() == {
            "inbox_receipt": {"kv": 3, "tables": 3, "matched": 3},
            "inbox_job": {"kv": 4, "tables": 4, "matched": 4},
        }
        answers = []
        for mode in store.MODES:
            monkeypatch.setenv("INBOX_STORE", mode)
            page = await feed.inbox("", "", "", "")
            answers.append({k: v for k, v in page.items() if k != "sources"})
        assert answers[0] == answers[1]
    finally:
        await conn.close()
        await close_engine()
