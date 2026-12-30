"""Finance change marks use period counts; content edits expire with the queue."""

from __future__ import annotations

from datetime import datetime

import pytest
from dashboard.console.finance import review_queue, review_queue_repo
from sqlalchemy import delete, update
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

pytestmark = pytest.mark.asyncio


async def test_marks_follow_period_membership_and_new_ids(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    left, right = datetime(2026, 12, 1), datetime(2027, 1, 1)
    async with get_session() as db:
        db.add_all(
            [
                EventRow(
                    source="gmail",
                    source_event_id=str(day),
                    account="fixture",
                    project="personal",
                    content_text="Transaction 11 USD",
                    metadata_={},
                    occurred_at=at,
                    triage_status="done",
                )
                for day, at in enumerate((left, right))
            ]
        )
    mark = await review_queue_repo.letters_mark(left, right)
    assert mark[0] == "1" and len(mark) == 2
    async with get_session() as db:
        await db.execute(update(EventRow).values(content_text="Transaction 12 USD"))
    assert await review_queue_repo.letters_mark(left, right) == mark
    async with get_session() as db:
        db.add(
            EventRow(
                source="gmail",
                source_event_id="new",
                account="fixture",
                project="personal",
                content_text="Transaction 13 USD",
                metadata_={},
                occurred_at=left,
                triage_status="done",
            )
        )
    added = await review_queue_repo.letters_mark(left, right)
    assert added[0] == "2" and int(added[1]) > int(mark[1])
    async with get_session() as db:
        await db.execute(delete(EventRow).where(EventRow.source_event_id == "new"))
    assert await review_queue_repo.letters_mark(left, right) == mark


async def test_content_only_changes_are_rebuilt_after_expiry(monkeypatch):
    calls = []

    async def mark(month):
        return "unchanged-count-and-max"

    async def collect(month):
        calls.append(month)
        return [{"open": True, "amount": len(calls)}]

    monkeypatch.setattr(review_queue, "_mark", mark)
    monkeypatch.setattr(review_queue, "_collect", collect)
    first = await review_queue.read("2026-12")
    assert (await review_queue.read("2026-12")) is first
    assert len(calls) == 1
    monkeypatch.setattr(review_queue, "MAX_AGE_S", 0)
    refreshed = await review_queue.read("2026-12")
    assert refreshed["items"][0]["amount"] == 2
