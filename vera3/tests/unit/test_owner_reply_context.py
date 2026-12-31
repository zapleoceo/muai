"""An owner answer without a reply mark counts only while the talk stays on one known topic."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_receipts
from sqlalchemy import select
from test_inbox_dispatch import event
from test_owner_reply import incoming
from test_owner_reply_review import queued
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.runtime_rapid import (
    handover,
    handover_card,
    owner_question,
    owner_reply,
)
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.timeutil import utc_naive_now

NOW = utc_naive_now()


def said(ident: int, *, own: bool = False, topics: tuple[str, ...] = ("дом",), text: str | None = None,
         status: str = "done", **meta: object) -> EventRow:
    """Message number and time follow the talk, the id follows the order of arrival."""
    number = int(meta.pop("number", ident))
    row = event(ident, account="synthetic", at=NOW + timedelta(seconds=number), status=status, meta={
        "chat_id": 200, "chat_kind": "private", "sender_id": OWNER_TG_ID if own else 200,
        "direction": "sent" if own else "received", "msg_id": 10 + number, **meta})
    row.triage_metadata = {"topics": list(topics)}
    row.content_text = text or f"Сообщение {ident}"
    return row


def as_row(event_row: EventRow) -> dict:
    return {"id": event_row.id, "source": event_row.source, "account": event_row.account,
            "meta": event_row.metadata_, "triage": event_row.triage_metadata, "content": event_row.content_text}


def asks() -> dict:
    return {"owner_decision": True, "matter": "choice", "question": "Когда?", "importance": 50,
            "_dispatcher": {"reaction": "needs_owner", "by": "queue:test", "confidence": 1}}


async def found(sqlite_db, *rows: EventRow) -> int | None:
    async with sqlite_db() as db:
        db.add_all(rows)
        await db.flush()
        return await owner_reply.find(db, as_row(rows[0]))


@pytest.mark.asyncio
@pytest.mark.parametrize("rows,expected", [
    ([said(2, own=True)], 2),
    ([said(2), said(3, own=True)], 3),
    ([said(2), said(3, own=True, reply_to_msg_id=12)], 3),
    ([said(2, own=True, topics=("отпуск",)), said(3, own=True)], 3),
    ([said(2, own=True, text="[voice]\n--- voice transcription ---\nЗавтра", media_kind="voice")], 2),
])
async def test_answer_in_the_same_talk_is_found(sqlite_db, rows, expected) -> None:
    assert await found(sqlite_db, said(1), *rows) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    [said(2, own=True, topics=("отпуск",))],
    [said(2, own=True, topics=())],
    [said(2, topics=("отпуск",)), said(3, own=True)],
    [said(2, topics=()), said(3, own=True)],
    [said(2, own=True, reply_to_msg_id=5)],
    [said(2, own=True, external_reply=True)],
    [said(2, own=True, text="[voice]")],
    [said(2, own=True, status="pending")],
    [said(2, own=True, chat_id=201)],
    [said(2, own=True, telegram_slot="other")],
])
async def test_other_topic_or_dialog_is_not_an_answer(sqlite_db, rows) -> None:
    assert await found(sqlite_db, said(1), *rows) is None


@pytest.mark.asyncio
async def test_group_talk_needs_an_explicit_private_reply(sqlite_db) -> None:
    group = {"chat_kind": "group"}
    assert await found(sqlite_db, said(1, **group), said(2, own=True, **group)) is None


@pytest.mark.asyncio
async def test_message_number_orders_events_that_arrived_backwards(sqlite_db) -> None:
    # Arrival: the answer first, then another topic that was raised only after it.
    first = said(9, number=1)
    assert await found(sqlite_db, first, said(2, own=True, number=2), said(1, number=3, topics=("отпуск",))) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("backwards", [False, True])
async def test_one_answer_to_three_messages_keeps_one_open_card(sqlite_db, monkeypatch, backwards) -> None:
    request = AsyncMock()
    monkeypatch.setattr(owner_question, "request_clarification", request)
    monkeypatch.setattr(owner_question.decision_kind, "for_owner", lambda values: True)
    rows = [said(1), said(2), said(3)]
    async with sqlite_db() as db:
        db.add_all([*rows, said(4, own=True)])
        await db.flush()
        order = [*(reversed(rows) if backwards else rows), rows[0]]
        for item in order:
            row, result = as_row(item), asks()
            assert not await owner_question.enqueue(db, row, result)
            if await handover.open_repeat(db, row) is None:
                await handover_card.open_card(db, row, result, handover_card.OWNER)
        await db.flush()
        card, = await db.scalars(select(RoomTaskRow))
        assert card.status == "open"
        refs = [ref["ref"] for ref in card.refs if ref["kind"] == "event"]
        assert sorted(refs) == ["1", "2", "3", "4"]
        assert "ждём собеседника" in card.next_action
        # Another topic of the same person opens its own card.
        other = said(5, topics=("отпуск",))
        db.add(other)
        await db.flush()
        assert await handover.open_repeat(db, as_row(other)) is None
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_message_of_an_open_case_does_not_ask_the_owner_again(sqlite_db, monkeypatch) -> None:
    request = AsyncMock()
    monkeypatch.setattr(owner_question, "request_clarification", request)
    monkeypatch.setattr(owner_question.decision_kind, "for_owner", lambda values: True)
    async with sqlite_db() as db:
        first, later = said(1), said(3, reply_to_msg_id=11)
        db.add_all([first, said(2, own=True), later])
        await db.flush()
        result = asks()
        assert not await owner_question.enqueue(db, as_row(first), result)
        key = await handover_card.open_card(db, as_row(first), result, handover_card.OWNER)
        assert not await owner_question.enqueue(db, as_row(later), asks())
        card = await handover.open_repeat(db, as_row(later))
        assert card.task_id == key and card.status == "open"
        assert {ref["ref"] for ref in card.refs if ref["kind"] == "event"} == {"1", "2", "3"}
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivered_question_yields_to_an_answer_without_a_reply_mark(sqlite_db) -> None:
    async with sqlite_db() as db:
        db.add_all([said(1), said(2, own=True)])
        await queued(db, "sent")
        for _ in range(2):
            assert await office_receipts.claim_incoming(db, utc_naive_now().isoformat()) is None
        question = await db.get(Item, (KIND, "1"))
        assert question.body["status"] == "review" and question.body["owner_reply_event"] == 2
        assert "answer" not in question.body
        card, = await db.scalars(select(RoomTaskRow))
        assert card.status == "open"
        moved = [row for row in await db.scalars(select(RoomTaskEventRow))
                 if (row.data or {}).get("question_state") == "review"]
        assert len(moved) == 1


def letter(ident: int, **meta: object) -> EventRow:
    row = event(ident, source="gmail", account="owner@example.test", at=NOW + timedelta(seconds=ident), meta={
        "thread_id": "t1", "message_id": f"<{ident}@example.test>", **meta})
    row.content_text = f"Письмо {ident}"
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [
    ({}, 2), ({"to": "Other <other@example.test>"}, None), ({"thread_id": "t2"}, None),
    ({"in_reply_to": "<9@example.test>"}, None), ({"direction": "received", "author_role": "counterparty"}, None),
])
async def test_mail_answer_is_linked_by_its_parent_and_recipient(sqlite_db, change, expected) -> None:
    asked = letter(1, direction="received", author_role="counterparty", **{"from": "Anna <anna@example.test>"})
    answer = letter(2, **{"direction": "sent", "author_role": "self", "to": "Anna <Anna@example.test>",
                          "in_reply_to": "<1@example.test>", **change})
    assert await found(sqlite_db, asked, answer) == expected


def test_incoming_without_a_known_topic_has_no_context() -> None:
    assert owner_reply.continues({**incoming(), "triage": {}}, []) is None
