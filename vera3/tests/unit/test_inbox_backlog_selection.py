"""«Ждут решения» читает остаток разбора за один раз, а отбор остаётся прежним."""
from __future__ import annotations

from datetime import timedelta

import inbox_backlog_matrix as matrix
import pytest
from dashboard.console.inbox import feed, recovery
from dashboard.console.studio_team import state as st
from sqlalchemy import event as sql_event
from test_inbox_dispatch import add, event
from vera_shared.db.engine import get_session
from vera_shared.inbox import jobs
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def test_narrow_candidates_select_the_same_inputs(sqlite_db, monkeypatch):
    await matrix.check_same_selection(monkeypatch)


async def test_a_card_of_any_state_holds_its_input(sqlite_db):
    await matrix.check_links([5, 4, 3, 2, 1])


async def _silent(sqlite_db, first: int, count: int) -> None:
    at = utc_naive_now() - timedelta(hours=1)
    await add(sqlite_db, *(event(n, received_at=at, at=at) for n in range(first, first + count)))


async def test_the_number_of_queries_does_not_follow_the_number_of_messages(sqlite_db):
    now = utc_naive_now()
    await st.put("inbox", "config", {"unified_since": jobs.stamp(now - timedelta(days=2))})
    await st.put("inbox", "recovery", {"since": jobs.stamp(now - timedelta(days=1))})
    async with get_session() as db:
        engine = db.get_bind()
    asked: list[str] = []

    def note(conn, cursor, statement, *rest):
        asked.append(statement)

    sql_event.listen(engine, "before_cursor_execute", note)
    try:
        seen = []
        for first, count in ((1, 3), (4, 3 * recovery.PAGE)):
            await _silent(sqlite_db, first, count)
            asked.clear()
            found, _ = await recovery.unfinished_ids(feed.BACKLOG_LIMIT)
            seen.append((len(found), len(asked)))
    finally:
        sql_event.remove(engine, "before_cursor_execute", note)
    assert [found for found, _ in seen] == [3, 3 + 3 * recovery.PAGE]
    assert seen[0][1] == seen[1][1] <= 10
    ids = [row["id"] for row in (await feed.inbox("", "undecided", "", ""))["items"]]
    assert len(ids) == feed.PAGE and (await feed.inbox("", "undecided", "", ""))["counts"]["undecided"] == seen[1][0]
