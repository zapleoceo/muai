"""A refused owner channel wakes private coordinators; uncertain sends are not replayed."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from bot_telegram import office_receipts
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from test_inbox_clarification import _reply
from test_inbox_one_triage import card, run
from test_inbox_owner_fast_route import prepare, verdict
from vera_shared.db import studio_state as st
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.clarification import KIND, answer_clarification
from vera_shared.inbox.runtime_rapid import handover_card, owner_fallback
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
REFUSED = type("TelegramForbiddenError", (Exception,), {})


async def test_unconfigured_sender_falls_back_after_the_pending_grace(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())
    now = utc_naive_now()
    send = AsyncMock()
    assert not await office.send_next(send, 0, 456)
    await owner_fallback.recover_pending(now)
    assert await card() is None and (await st.find(KIND, "1"))["delivery"] == "pending"
    after_grace = now + owner_fallback.PENDING_GRACE + timedelta(seconds=1)
    await owner_fallback.recover_pending(after_grace)
    await owner_fallback.recover_pending(after_grace)
    assert not await office.send_next(send, 123, 456)
    send.assert_not_awaited()
    assert (await st.find(KIND, "1"))["delivery"] == "manual"
    task = await card()
    assert task.project == "personal" and (await st.find(repo.RECEIPT, "1"))["task_id"] == task.task_id
    async with sqlite_db() as db:
        notices = list(await db.scalars(select(RoomMessageRow)))
    assert len(notices) == 2 and {notice.to_agent for notice in notices} == {"dot", "claude-duet"}


@pytest.mark.parametrize("degrade", ["importance", "hidden", "work"])
async def test_a_policy_change_before_delivery_keeps_the_right_private_boundary(sqlite_db, degrade):
    await prepare(sqlite_db)
    await run(verdict())
    async with sqlite_db() as db:
        event = await db.get(EventRow, 1)
        if degrade == "importance":
            event.importance = 60
        elif degrade == "hidden":
            event.triage_status = "hidden"
        else:
            event.project = "itstep"
    send = AsyncMock()
    assert not await office.send_next(send, 123, 456)
    assert not await office.send_next(send, 123, 456)
    send.assert_not_awaited()
    assert (await st.find(KIND, "1"))["delivery"] == "manual"
    task = await card()
    async with sqlite_db() as db:
        notices = list(await db.scalars(select(RoomMessageRow)))
    if degrade == "importance":
        assert task.project == "personal"
        assert len(notices) == 2 and all("25" not in notice.body for notice in notices)
    else:
        assert task is None and not notices


@pytest.mark.parametrize("dispatch", ["telegram", "watcher"])
@pytest.mark.parametrize("change", ["work_rebind", "verified_binding_removed"])
async def test_a_chat_binding_change_cancels_an_old_personal_question(sqlite_db, dispatch, change):
    await prepare(sqlite_db, source="telegram", account="primary",
                  meta={"chat_id": "-1000000000022", "direction": "received", "chat_kind": "group"})
    if change == "verified_binding_removed":
        async with sqlite_db() as db:
            db.add(ProjectMembershipRow(project="personal", kind="chat", key="22", source="test"))
    await run(verdict())
    assert (await st.find(KIND, "1"))["delivery"] == "pending"
    async with sqlite_db() as db:
        assert (await db.get(EventRow, 1)).project == "personal"
        if change == "work_rebind":
            db.add(ProjectMembershipRow(project="itstep", kind="chat", key="22", source="test"))
        else:
            await db.delete(await db.get(ProjectMembershipRow, ("personal", "chat", "22")))
    send = AsyncMock()
    if dispatch == "watcher":
        await owner_fallback.recover_pending(utc_naive_now() + owner_fallback.PENDING_GRACE + timedelta(seconds=1))
    assert not await office.send_next(send, 123, 456)
    send.assert_not_awaited()
    assert (await st.find(KIND, "1"))["delivery"] == "manual" and await card() is None
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomMessageRow)))


async def test_definite_refusal_immediately_hands_over_once(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())
    send = AsyncMock(side_effect=REFUSED())
    assert await office.send_next(send, 123, 456)
    question = await st.find(KIND, "1")
    task = await card()
    assert question["delivery"] == "manual" and question["unasked"]
    assert "retry_at" not in question and "repeat_at" not in question
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["task_id"] == task.task_id and receipt["handover"] == "owner"
    await office_receipts.settle(KIND, "1", 123, 456, None, REFUSED())
    assert not await office.send_next(send, 123, 456)
    send.assert_awaited_once()
    async with sqlite_db() as db:
        notices = list(await db.scalars(select(RoomMessageRow).where(
            RoomMessageRow.task_id == task.task_id)))
    assert len(notices) == 2 and {row.to_agent for row in notices} == {"dot", "claude-duet"}


async def test_unknown_send_keeps_the_existing_receipt_recovery(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())
    send = AsyncMock(side_effect=TimeoutError())
    assert await office.send_next(send, 123, 456)
    question = await st.find(KIND, "1")
    assert question["delivery"] == "unknown" and question["repeat_at"]
    assert await card() is None
    assert not await office.send_next(send, 123, 456)
    send.assert_awaited_once()


async def test_an_owner_answer_during_send_prevents_an_escalation(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())

    async def answered(*args):
        async with sqlite_db() as db:
            assert await answer_clarification(db, 1, "Ничего делать не надо", by="owner")
        raise REFUSED()

    assert await office.send_next(AsyncMock(side_effect=answered), 123, 456)
    assert (await st.find(KIND, "1"))["status"] == "answered"
    assert (await st.find(jobs.INPUT, "1"))["state"] == "queued"
    assert await card() is None


async def test_cancelled_transaction_retries_database_work_without_resending(sqlite_db, monkeypatch):
    await prepare(sqlite_db)
    await run(verdict())
    escalate = handover_card.escalate
    calls = 0

    async def cancelled_once(db, task):
        nonlocal calls
        calls += 1
        if calls == 1:
            cancelled = type("Deadlock", (Exception,), {"sqlstate": "40P01"})()
            raise DBAPIError("cancelled", {}, cancelled)
        await escalate(db, task)

    monkeypatch.setattr(handover_card, "escalate", cancelled_once)
    send = AsyncMock(side_effect=REFUSED())
    assert await office.send_next(send, 123, 456)
    assert calls == 2 and (await st.find(KIND, "1"))["delivery"] == "manual"
    send.assert_awaited_once()
    async with sqlite_db() as db:
        notices = list(await db.scalars(select(RoomMessageRow)))
    assert len(notices) == 2


async def test_a_late_verified_reply_is_correlated_after_private_handover(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())
    send = AsyncMock(side_effect=TimeoutError())
    assert await office.send_next(send, 123, 456)
    original = send.await_args.args[1]
    question = await st.find(KIND, "1")
    await st.put(KIND, "1", {**question, "delivery": "sending", "attempts": 2})
    await office_receipts.settle(KIND, "1", 123, 456, None, REFUSED())
    assert (await st.find(KIND, "1"))["delivery"] == "manual"
    assert await office.handle_reply(_reply(original, "Ничего делать не надо"), 123, 456)
    question = await st.find(KIND, "1")
    assert question["status"] == "answered" and question["delivery"] == "sent"
    assert (await st.find(repo.RECEIPT, "1"))["task_id"] == (await card()).task_id
    assert not await office.send_next(send, 123, 456)
    send.assert_awaited_once()
