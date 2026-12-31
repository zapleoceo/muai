"""Delivered questions yield to late owner replies without another send or false closure."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_receipts
from sqlalchemy import select
from test_owner_reply import seed
from test_owner_reply_review import queued
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.clarification import KIND, is_answered
from vera_shared.inbox.runtime_rapid import owner_reply_review
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_reply_after_delivery_is_reviewed_without_resending(sqlite_db):
    await seed(sqlite_db)
    async with sqlite_db() as db:
        await queued(db, "sent")
        question = await db.get(Item, (KIND, "1"))
        question.body = {**question.body, "message_id": 321, "attempts": 1}
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        assert question.body["status"] == "review"
        assert question.body["delivery"] == "sent"
        assert question.body["message_id"] == 321
        assert question.body["attempts"] == 1
        assert question.body["digest"] == "old-attempt"
        assert question.body["owner_reply_event"] == 2
        assert not is_answered(question.body, 1)
        assert "repeat_at" not in question.body
        task = await db.get(RoomTaskRow, (office_room(), question.body["task_id"]))
        assert task.status == "open"
        assert {ref["ref"] for ref in task.refs if ref["kind"] == "event"} == {"1", "2"}
        before = list(task.refs)
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        assert task.refs == before


@pytest.mark.asyncio
async def test_delivered_question_is_rechecked_when_reply_arrives_later(sqlite_db):
    await seed(sqlite_db, status="pending")
    async with sqlite_db() as db:
        await queued(db, "sent")
        question = await db.get(Item, (KIND, "1"))
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        assert question.body["status"] == "open"
        assert question.body["delivery"] == "sent"
        assert not list(await db.scalars(select(RoomTaskRow)))
        reply = await db.get(EventRow, 2)
        reply.triage_status = "done"
        await db.flush()
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        assert question.body["status"] == "review"
        assert question.body["owner_reply_event"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"room": "other"}, {"status": "answered"}, {"owner_decision": False},
    {"project": "itstep"}, {"event_id": "1"},
])
async def test_delivered_review_respects_question_boundaries(sqlite_db, change):
    await seed(sqlite_db)
    async with sqlite_db() as db:
        await queued(db, "sent")
        question = await db.get(Item, (KIND, "1"))
        question.body = {**question.body, **change}
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        assert question.body["status"] == change.get("status", "open")
        assert question.body["delivery"] == "sent"
        assert not list(await db.scalars(select(RoomTaskRow)))


@pytest.mark.asyncio
async def test_delivered_review_rotates_past_unanswered_questions(sqlite_db):
    await seed(sqlite_db)
    async with sqlite_db() as db:
        original = await queued(db, "sent")
        for ident in range(10, 32):
            db.add(Item(kind=KIND, id=str(ident), body={**original, "event_id": ident}))
        question = await db.get(Item, (KIND, "1"))
        question.body = {**question.body, "reply_checked_at": "2000-01-01"}
        await db.flush()
        await owner_reply_review.review_delivered(db, "2026-12-31T18:00:00")
        assert question.body["status"] == "open"
        rows = list(await db.scalars(select(Item).where(Item.kind == KIND)))
        assert sum(row.body.get("reply_checked_at") == "2026-12-31T18:00:00" for row in rows) == 20
        await owner_reply_review.review_delivered(db, "2026-12-31T18:00:01")
        assert question.body["status"] == "review"


@pytest.mark.asyncio
async def test_bot_reviews_delivered_question_without_any_send(sqlite_db):
    from bot_telegram import office_questions

    await seed(sqlite_db)
    async with sqlite_db() as db:
        await queued(db, "sent")
    send = AsyncMock()
    assert not await office_questions.send_next(send, 123, 456)
    assert not await office_questions.send_next(send, 123, 456)
    send.assert_not_awaited()
    async with sqlite_db() as db:
        question = await db.get(Item, (KIND, "1"))
        assert question.body["status"] == "review"
        assert question.body["delivery"] == "sent"
        assert len(list(await db.scalars(select(RoomTaskRow)))) == 1


@pytest.mark.asyncio
async def test_unrelated_late_reply_does_not_resolve_delivered_question(sqlite_db):
    await seed(sqlite_db)
    async with sqlite_db() as db:
        await queued(db, "sent")
        reply = await db.get(EventRow, 2)
        reply.metadata_ = {**reply.metadata_, "reply_to_msg_id": 999}
        await db.flush()
        await owner_reply_review.review_delivered(db, utc_naive_now().isoformat())
        question = await db.get(Item, (KIND, "1"))
        assert question.body["status"] == "open"
        assert question.body["delivery"] == "sent"
        assert "owner_reply_event" not in question.body
        assert not list(await db.scalars(select(RoomTaskRow)))
