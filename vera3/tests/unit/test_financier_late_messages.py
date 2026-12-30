"""Only eligible late postings get a bounded lookup of their original event."""
from datetime import timedelta

import pytest
from dashboard.console.financier import event_outcome, event_queue, late_messages
from sqlalchemy import event as sql_event
from test_inbox_dispatch import add, event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_money import EventMoneyRow as Money
from vera_shared.timeutil import utc_naive_now


def review(key, decision="no_operation", **extra):
    return Doc(kind=event_queue.KIND, id=str(key), body={"decision": decision, **extra})


@pytest.mark.asyncio
async def test_late_lookup_uses_numeric_keys_and_keeps_older_amounts(sqlite_db):
    since = utc_naive_now() - timedelta(days=45)
    old = since - timedelta(days=1)
    await add(sqlite_db, event(1, at=since), event(2, at=old), event(3, at=old),
              event(4, status="hidden"), event(5), event(6), event(7), event(8),
              review(1), review(2), review(3), review(4), review(5, operation=2),
              review(6, "include"), review("07"), review(8, "waiting_recognition"),
              review("manual"), review(2**63), review(99))
    await add(sqlite_db, *(Money(event_id=3, amount=n, currency="USD", occurred_at=old) for n in (7, 3)))
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.lower().split()))

    async with sqlite_db() as db:
        engine = db.bind.sync_engine
        sql_event.listen(engine, "before_cursor_execute", capture)
        try:
            messages = await late_messages.candidates(db, event_outcome.SETTLED, since)
        finally:
            sql_event.remove(engine, "before_cursor_execute", capture)
    assert set(messages) == {1, 3, 8}
    assert messages[1]["money"] == []
    assert [m["amount"] for m in messages[3]["money"]] == [7, 3]
    reads = [sql for sql in statements if "from events " in sql]
    assert len(reads) == 1 and "where events.id in (" in reads[0]


@pytest.mark.asyncio
async def test_late_lookup_pages_and_skips_noncanonical_keys(sqlite_db):
    since = utc_naive_now() - timedelta(days=1)
    await add(sqlite_db, *(review(i) for i in range(1, 503)), event(1), event(502), review("+503"),
              review("５０４"), event(503), event(504))
    async with sqlite_db() as db:
        assert set(await late_messages.candidates(db, event_outcome.SETTLED, since)) == {1, 502}
