"""Queued questions yield to a confirmed reply without settling the underlying case."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_receipts
from sqlalchemy import select
from test_owner_reply import incoming, seed
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.clarification import KIND, answer_clarification, is_answered
from vera_shared.inbox.runtime_rapid import handover_card, owner_reply_review
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now


async def queued(db, delivery: str) -> dict:
    body = {"room": office_room(), "event_id": 1, "status": "open",
            "owner_decision": True, "project": "personal", "question": "Когда забрать ключи?",
            "owner_context": "Собеседник просит согласовать время передачи ключей.",
            "delivery": delivery, "at": utc_naive_now().isoformat(),
            "retry_at": "2000-01-01", "repeat_at": "2000-01-01", "digest": "old-attempt"}
    db.add(Item(kind=KIND, id="1", body=body))
    db.add(Item(kind="inbox_receipt", id="1", body={"decision": "memory", "review": True}))
    await db.flush()
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["pending", "rejected", "unknown"])
async def test_reply_before_delivery_goes_to_agent_once(sqlite_db, monkeypatch, delivery):
    await seed(sqlite_db)
    monkeypatch.setattr(office_receipts, "telegram_allowed", AsyncMock(return_value=True))
    async with sqlite_db() as db:
        original = await queued(db, delivery)
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        question = await db.get(Item, (KIND, "1"))
        assert question.body["status"] == "review"
        assert question.body["owner_reply_event"] == 2
        assert question.body["delivery"] == ("unknown" if delivery == "unknown" else "manual")
        assert question.body["digest"] == original["digest"]
        assert "repeat_at" not in question.body and "retry_at" not in question.body
        assert "answer" not in question.body and not is_answered(question.body, 1)
        tasks = list(await db.scalars(select(RoomTaskRow)))
        assert len(tasks) == 1 and tasks[0].status == "open"
        assert {ref["ref"] for ref in tasks[0].refs if ref["kind"] == "event"} == {"1", "2"}
        receipt = await db.get(Item, ("inbox_receipt", "1"))
        assert receipt.body["decision"] == "action" and receipt.body["review"] is False
        assert receipt.body["task_id"] == tasks[0].task_id == question.body["task_id"]


@pytest.mark.asyncio
async def test_unrelated_reply_keeps_question_deliverable(sqlite_db, monkeypatch):
    await seed(sqlite_db)
    monkeypatch.setattr(office_receipts, "telegram_allowed", AsyncMock(return_value=True))
    async with sqlite_db() as db:
        await queued(db, "pending")
        reply = await db.get(EventRow, 2)
        reply.metadata_ = {**reply.metadata_, "reply_to_msg_id": 999}
        claim = await office_receipts.claim_incoming(db, utc_naive_now().isoformat())
        assert claim is not None
        assert (await db.get(Item, (KIND, "1"))).body["delivery"] == "sending"
        assert not list(await db.scalars(select(RoomTaskRow)))


@pytest.mark.asyncio
async def test_existing_topic_card_is_reused(sqlite_db):
    await seed(sqlite_db)
    async with sqlite_db() as db:
        row = incoming()
        row["id"] = 3
        card = await handover_card.open_card(db, row, {"importance": 50}, handover_card.OWNER)
        existing = await db.get(RoomTaskRow, (office_room(), card))
        existing.next_action = "Сверить контекст без повторной отправки"
        original_step = existing.next_action
        before = utc_naive_now()
        existing.updated_at = before - timedelta(days=1)
        earlier = await db.get(EventRow, 1)
        db.add(EventRow(id=3, source="telegram", source_event_id="3", account=earlier.account,
                        occurred_at=earlier.occurred_at, content_text=earlier.content_text,
                        metadata_=earlier.metadata_, triage_metadata=earlier.triage_metadata,
                        triage_status="done"))
        await queued(db, "pending")
        question = await db.get(Item, (KIND, "1"))
        assert await owner_reply_review.hand_over(db, question, earlier)
        assert question.body["task_id"] == card
        assert len(list(await db.scalars(select(RoomTaskRow)))) == 1
        assert existing.updated_at >= before
        assert existing.next_action == original_step


@pytest.mark.asyncio
async def test_owner_can_answer_after_delegation_but_agent_cannot(sqlite_db):
    await seed(sqlite_db)
    async with sqlite_db() as db:
        await queued(db, "unknown")
        question = await db.get(Item, (KIND, "1"))
        event = await db.get(EventRow, 1)
        assert await owner_reply_review.hand_over(db, question, event)
        with pytest.raises(ValueError, match="решает только"):
            await answer_clarification(db, 1, "Согласовано", by="broker-codex")
        assert await answer_clarification(db, 1, "Планы изменились, ключи завтра не забираем", by="owner")
        assert question.body["status"] == "answered"
        assert question.body["owner_reply_event"] == 2
        assert is_answered(question.body, 1)
        assert (await db.get(Item, ("inbox_job", "1"))).body["state"] == "queued"

