"""PostgreSQL: starting from the receipts returns the same page as the join on the text key alone."""
from __future__ import annotations

import os
from datetime import timedelta

import pytest
import pytest_asyncio
from dashboard.console.inbox import continuity, recovery_query
from dashboard.console.studio_team import state as st
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models import EventRow as Event
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.clarification import KIND
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

LOW, HIGH = -(2 ** 63), 2 ** 63 - 1
FOREIGN, HIDDEN, FRESH, SCHEDULED, TASK, OPEN = 40, 41, 42, 43, 44, 45
GOOD = [LOW, -5, *range(1, continuity.PAGE + 4), HIGH]
# No events.id is written like this, though some of these texts look like a number.
TEXT_KEYS = ["abc", "", "-", "5x", "1.5", "007", "-0", "+3", " 2", "9223372036854775808",
             "-9223372036854775809", "99999999999999999999"]


async def _seed(receipt: dict, *, answered: bool) -> None:
    now = utc_naive_now()
    async with get_session() as db:
        db.add_all([Event(
            id=ident, source="foreign" if ident == FOREIGN else "telegram", source_event_id=str(ident),
            content_text="synthetic", occurred_at=now, triage_status="hidden" if ident == HIDDEN else "done",
            received_at=now if ident == FRESH else now - timedelta(hours=1))
            for ident in (*GOOD, FOREIGN, HIDDEN, FRESH, SCHEDULED, TASK, OPEN, 0, 60)])
    # Events 0 and 60 have no receipt. The key "-0" must not reach the first one.
    for key in (*map(str, (*GOOD, FOREIGN, HIDDEN, FRESH, SCHEDULED, TASK, OPEN)), *TEXT_KEYS):
        await st.put(repo.RECEIPT, key, {**receipt, "task_id": "card" if key == str(TASK) else None})
        if answered or key == str(OPEN):
            await st.put(KIND, key, {"room": office_room(), "status": "open" if key == str(OPEN) else "answered",
                                     "answer": "synthetic"})
    await st.put(jobs.INPUT, str(SCHEDULED), {"state": "queued", "due": jobs.stamp(now)})


@pytest_asyncio.fixture
async def schema(pg_schema_reset):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    await close_engine()
    engine = await init_engine(url)
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        yield
    finally:
        await close_engine()


async def _ids(query) -> list[int]:
    async with get_session() as db:
        return list(await db.scalars(query))


@pytest.mark.parametrize(("name", "receipt", "answered", "extra"), [
    # Only the restoring query looks at the age and at the schedule.
    ("_pending", {"decision": "pending"}, False, []),
    ("_pending", {"decision": "memory", "review": True}, True, []),
    ("_unresolved", {"decision": "memory", "answer_unresolved": True}, True, [FRESH, SCHEDULED]),
])
@pytest.mark.asyncio
async def test_same_page_as_the_text_join(schema, monkeypatch, name, receipt, answered, extra):
    await _seed(receipt, answered=answered)
    now = utc_naive_now()

    def page(after: int):
        return continuity._pending(after, now) if name == "_pending" else continuity._unresolved(after)

    expected = sorted([*GOOD, *extra])
    cursors = [LOW, -6, -5, 0, 3, continuity.PAGE, FOREIGN, HIGH - 1, HIGH]
    fresh = {after: await _ids(page(after)) for after in cursors}
    # Without the numeric condition this is exactly the previous query.
    monkeypatch.setattr(recovery_query, "item_event_id", lambda item: Event.id)
    assert fresh == {after: await _ids(page(after)) for after in cursors}
    assert fresh == {after: [i for i in expected if i > after][:continuity.PAGE] for after in cursors}
    assert len(fresh[0]) == continuity.PAGE and fresh[HIGH] == []
