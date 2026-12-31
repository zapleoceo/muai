"""Synthetic owner choices bypass executor availability, without executing payments."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as office
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_clarification import _reply
from test_inbox_dispatch import add, event
from test_inbox_one_triage import card, incoming, run, said
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.inbox import alarm, jobs
from vera_shared.inbox.clarification import KIND, read_answer
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
QUESTION = "Оплатить 25 единиц за продление или отказаться?"
SUMMARY = "Сервис предлагает продление за 25 единиц, требуется выбор владельца."


def verdict(**over):
    return said(
        question=QUESTION,
        owner_context=SUMMARY,
        owner_decision=True,
        matter="choice",
        **over,
    )


async def prepare(db, *, source="gmail", account="owner@example.invalid", meta=None, **over):
    await incoming(
        db,
        source=source,
        account=account,
        importance=90,
        meta=meta if meta is not None else {"from": "service@example.invalid", "direction": "received"},
        **over,
    )
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now - timedelta(hours=1))})
    async with db() as session:
        row = await session.get(EventRow, 1)
        row.received_at = now - timedelta(seconds=30)
        row.content_text = (
            "Продлить услугу за 25 единиц или отказаться? Требуется ваш выбор."
        )
    return now - timedelta(seconds=30)


@pytest.mark.parametrize("availability", ["both_busy", "both_offline", "ready"])
async def test_question_delivery_does_not_wait_for_an_executor(
    sqlite_db, monkeypatch, availability
):
    intake = await prepare(sqlite_db)
    # Any path reaching executor handover is a regression, regardless of roster state.
    from vera_shared.inbox.runtime_rapid import handover

    monkeypatch.setattr(
        handover, "open_card", AsyncMock(side_effect=AssertionError(availability))
    )
    result = verdict()
    result["_dispatcher"]["urgent"] = True
    receipt = await run(result)
    assert not await st.find(alarm.KIND, "1")
    question = await st.find(KIND, "1")
    assert receipt["review"] and not receipt["task_id"] and await card() is None
    assert question["delivery"] == "pending" and question["owner_decision"]
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    delivered = utc_naive_now()
    elapsed = (delivered - intake).total_seconds()
    print(
        f"SYNTHETIC {availability}: intake={intake.isoformat()} queued={question['at']} "
        f"sent_readback={delivered.isoformat()} elapsed_s={elapsed:.3f}"
    )
    assert elapsed <= 60
    body = send.await_args.args[1]
    assert QUESTION in body and SUMMARY in body and "#inbox:1" in body
    assert "authuser=owner%40example.invalid#all/1" in body
    assert (await st.find(KIND, "1"))["delivery"] == "sent"
    assert not await office.send_next(send, 123, 456)
    send.assert_awaited_once()


async def test_duplicate_source_and_question_are_delivered_once(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())
    await run(verdict(), rechecks=1)
    now = utc_naive_now()
    duplicate = event(
        2,
        source="gmail",
        account="owner@example.invalid",
        importance=90,
        received_at=now,
        meta={"from": "service@example.invalid", "direction": "received"},
    )
    duplicate.content_text = (
        "Продлить услугу за 25 единиц или отказаться? Требуется ваш выбор."
    )
    await add(sqlite_db, duplicate)
    from test_inbox_recovery import lease
    from vera_shared.inbox.runtime_rapid import rapid

    await rapid.process_event(await lease(2), agent=AsyncMock(return_value=verdict()))
    assert (await st.find(KIND, "2"))["grouped_with"] == "1"
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    assert not await office.send_next(send, 123, 456)
    send.assert_awaited_once()


async def test_reply_uses_the_existing_callback_and_does_not_repeat(sqlite_db):
    await prepare(sqlite_db)
    await run(verdict())
    send = AsyncMock(return_value=42)
    assert await office.send_next(send, 123, 456)
    assert await office.handle_reply(
        _reply(send.await_args.args[1], "Ничего делать не надо"), 123, 456
    )
    assert (await read_answer(1))["owner_answer"] == "Ничего делать не надо"
    assert (await st.find(jobs.INPUT, "1"))["state"] == "queued"
    await run(verdict(), clarification=True)
    assert (await st.find(KIND, "1"))["status"] == "answered"
    assert await card() is None
    assert not await office.send_next(send, 123, 456)


@pytest.mark.parametrize(
    "change", ["unsure", "no_text", "work", "instruction", "no_context", "no_choice"]
)
async def test_uncertain_or_incomplete_decision_keeps_private_handover(
    sqlite_db, change
):
    await prepare(sqlite_db)
    result = verdict()
    if change == "unsure":
        result["_dispatcher"]["confidence"] = 0.1
    elif change == "instruction":
        result["_dispatcher"]["agent_instruction"] = True
    elif change == "work":
        result.update(matter="work", owner_decision=False)
    elif change == "no_context":
        result["owner_context"] = ""
    elif change == "no_choice":
        result["question"] = "Как поступить с этим сообщением?"
    else:
        async with sqlite_db() as session:
            (await session.get(EventRow, 1)).content_text = ""
    await run(result)
    assert not await st.find(KIND, "1")
    assert await card() is not None


async def test_closed_question_is_never_reopened(sqlite_db):
    await prepare(sqlite_db)
    await st.put(
        KIND,
        "1",
        {"room": "main", "event_id": 1, "status": "answered", "answer": "Отказаться"},
    )
    await run(verdict())
    assert (await st.find(KIND, "1"))["status"] == "answered"
    assert not await office.send_next(AsyncMock(), 123, 456)
    assert await card() is None


async def test_guessed_veranda_label_does_not_discard_a_personal_mail_decision(
    sqlite_db,
):
    await prepare(sqlite_db, project="veranda")
    await run(verdict(project="veranda"))
    assert (await st.find(KIND, "1"))["delivery"] == "pending"
    assert await card() is None


async def test_previous_handover_path_reproduces_the_executor_queue(
    sqlite_db, monkeypatch
):
    from vera_shared.inbox.runtime_rapid import handover

    await prepare(sqlite_db)
    monkeypatch.setattr(
        handover.owner_question, "enqueue", AsyncMock(return_value=False)
    )
    receipt = await run(verdict())
    assert receipt["handover"] == "owner" and await card() is not None
    assert not await st.find(KIND, "1")


async def test_refused_channel_immediately_addresses_private_coordinators(sqlite_db):
    await prepare(sqlite_db)
    async with sqlite_db() as session:
        row = await session.get(EventRow, 1)
        row.metadata_ = {**row.metadata_, "bulk": True}
    await run(verdict())
    assert not await st.find(KIND, "1")
    task = await card()
    async with sqlite_db() as session:
        notices = list(await session.scalars(select(RoomMessageRow).where(
            RoomMessageRow.task_id == task.task_id)))
    assert {notice.to_agent for notice in notices} == {"dot", "claude-duet"}
    assert all(QUESTION not in notice.body and SUMMARY not in notice.body for notice in notices)
