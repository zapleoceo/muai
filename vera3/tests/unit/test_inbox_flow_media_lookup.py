"""The flow report must not scan the events table for each batch of inputs."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import flow
from sqlalchemy import event as sql_event
from test_inbox_dispatch import add, event
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_media_lookup_by_primary_key_keeps_all_inputs(sqlite_db):
    refs = ["1", "2", "3", "4", "01", "+1", " 1", "1.0", "other", str(2**63), "9" * 80]
    inputs = [("event", ref) for ref in refs] + [("system", "1")]
    now = utc_naive_now()
    await add(sqlite_db, event(1, meta={"media_recognition": "ok"}),
              event(2, status="media_pending"), event(3, meta={"media_kind": "video"}),
              *(InboxItemRow(id=i, source_kind=kind, source_ref=ref, source=str(i),
                             received_at=now, status="decided") for i, (kind, ref) in enumerate(inputs, 1)))
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.lower().split()))

    async with sqlite_db() as db:
        engine = db.bind.sync_engine
        sql_event.listen(engine, "before_cursor_execute", capture)
        try:
            rows = await flow._facts(db, [(i, 70_000, False) for i in range(1, len(inputs) + 1)])
        finally:
            sql_event.remove(engine, "before_cursor_execute", capture)
    assert len(rows) == len(inputs)
    assert {row["source"] for row in rows if row["media"]} == {"1", "2"}
    reads = [sql for sql in statements if " events " in sql]
    assert len(reads) == 1 and "where events.id in (" in reads[0]
    assert "content_text" not in reads[0]


@pytest.mark.asyncio
async def test_invalid_refs_do_not_hit_database():
    session = AsyncMock()
    assert await flow._media_refs(session, {"", "--1", "１", "-0", str(-(2**63) - 1)}) == set()
    session.scalars.assert_not_awaited()
