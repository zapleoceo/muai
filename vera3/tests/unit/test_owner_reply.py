"""Synthetic outgoing replies must not settle deals or cross conversation boundaries."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from test_inbox_dispatch import add, event
from vera_shared.inbox.runtime_rapid import handover_card, owner_question, owner_reply
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.timeutil import utc_naive_now


def incoming() -> dict:
    return {"id": 1, "source": "telegram", "account": "synthetic",
            "meta": {"chat_id": 200, "chat_kind": "private", "sender_id": 200, "msg_id": 11},
            "triage": {"topics": ["дом"]}, "content": "Когда забрать ключи?"}


def outgoing() -> dict:
    row = incoming()
    return {**row, "id": 2, "content": "Завтра", "meta": {
        **row["meta"], "sender_id": OWNER_TG_ID, "direction": "sent",
        "msg_id": 12, "reply_to_msg_id": 11}}


def test_explicit_reply_is_context_not_a_deal_result() -> None:
    assert owner_reply.confirms(incoming(), outgoing())
    row = outgoing()
    row["meta"]["media_kind"] = "voice"
    assert owner_reply.confirms(incoming(), row)


@pytest.mark.parametrize("field,value", [
    ("sender_id", 201), ("direction", "received"), ("chat_id", 201),
    ("chat_kind", "group"), ("reply_to_msg_id", 10), ("reply_to_msg_id", None),
    ("thread_id", 1), ("message_thread_id", 1), ("telegram_slot", "other"),
])
def test_unconfirmed_reply_is_rejected(field: str, value: object) -> None:
    row = outgoing()
    row["meta"][field] = value
    assert not owner_reply.confirms(incoming(), row)


def test_account_topic_and_empty_voice_boundaries() -> None:
    for change in ({"account": "other"}, {"triage": {"topics": ["отпуск"]}}, {"content": ""}):
        assert not owner_reply.confirms(incoming(), {**outgoing(), **change})


@pytest.mark.parametrize("content", ["[voice]", "[audio]"])
def test_unrecognized_voice_is_not_an_owner_answer(content: str) -> None:
    assert not owner_reply.confirms(incoming(), {**outgoing(), "content": content})


async def seed(db, *, status: str = "done", nature: str = "my_intent", older: bool = False) -> None:
    a, b = incoming(), outgoing()
    now = utc_naive_now()
    await add(db, event(1, account=a["account"], meta=a["meta"], at=now),
              event(2, account=b["account"], meta=b["meta"], status=status, nature=nature,
                    at=now + timedelta(seconds=-1 if older else 1)))


@pytest.mark.asyncio
async def test_ingestion_order_is_irrelevant_and_find_is_idempotent(sqlite_db) -> None:
    await seed(sqlite_db)
    async with sqlite_db() as db:
        assert await owner_reply.find(db, incoming()) == 2
        assert await owner_reply.find(db, incoming()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"status": "pending"}, {"older": True}])
async def test_only_triaged_owner_messages_after_the_input_are_candidates(sqlite_db, change: dict) -> None:
    await seed(sqlite_db, **change)
    async with sqlite_db() as db:
        assert await owner_reply.find(db, incoming()) is None


@pytest.mark.asyncio
async def test_model_nature_does_not_hide_a_reply_whose_author_is_the_owner(sqlite_db) -> None:
    await seed(sqlite_db, nature="world_event")
    async with sqlite_db() as db:
        assert await owner_reply.find(db, incoming()) == 2


@pytest.mark.asyncio
async def test_existing_reply_prevents_owner_enqueue_and_preserves_both_sources(sqlite_db, monkeypatch) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.intake_common import office_room

    await seed(sqlite_db)
    request = AsyncMock()
    monkeypatch.setattr(owner_question, "request_clarification", request)
    result = {"owner_decision": True, "matter": "choice", "question": "Когда?",
              "importance": 50, "_dispatcher": {"reaction": "needs_owner", "by": "queue:test", "confidence": 1}}
    monkeypatch.setattr(owner_question.decision_kind, "for_owner", lambda values: True)
    async with sqlite_db() as db:
        assert not await owner_question.enqueue(db, incoming(), result)
        assert result["_owner_reply_event"] == 2
        key = await handover_card.open_card(db, incoming(), result, handover_card.OWNER)
        task = await db.get(RoomTaskRow, (office_room(), key))
        assert task.status == "open"
        assert {ref["ref"] for ref in task.refs if ref["kind"] == "event"} == {"1", "2"}
        assert "не подтверждает завершение" in task.next_action
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_reply_does_not_generate_another_urgent_notice(monkeypatch) -> None:
    from vera_shared.inbox.runtime_rapid import handover

    send = AsyncMock()
    monkeypatch.setattr(handover, "raise_alarm", send)
    result = {"_owner_reply_event": 2, "_dispatcher": {
        "urgent": True, "reaction": "needs_owner"}}
    assert not await handover.announce(AsyncMock(), incoming(), result, "vera-inbox-1")
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_three_inputs_and_owner_replies_keep_one_open_case(sqlite_db, monkeypatch) -> None:
    from sqlalchemy import select
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.inbox.runtime_rapid import handover

    now = utc_naive_now()
    rows = []
    for i in range(3):
        a, b = incoming(), outgoing()
        a["id"], b["id"] = i * 2 + 1, i * 2 + 2
        a["meta"]["msg_id"] = 11 + i * 2
        a["meta"]["reply_to_msg_id"] = 9 + i * 2 if i else None
        b["meta"].update(msg_id=12 + i * 2, reply_to_msg_id=11 + i * 2)
        rows.append(a)
        await add(sqlite_db,
                  event(b["id"], account=b["account"], meta=b["meta"],
                        nature="my_intent", at=now + timedelta(seconds=i * 2 + 1)),
                  event(a["id"], account=a["account"], meta=a["meta"],
                        at=now + timedelta(seconds=i * 2)))
    request = AsyncMock()
    monkeypatch.setattr(owner_question, "request_clarification", request)
    monkeypatch.setattr(owner_question.decision_kind, "for_owner", lambda values: True)
    async with sqlite_db() as db:
        for row in rows:
            result = {"owner_decision": True, "matter": "choice", "question": "Когда?",
                      "importance": 50, "_dispatcher": {
                          "reaction": "needs_owner", "by": "queue:test", "confidence": 1}}
            assert not await owner_question.enqueue(db, row, result)
            repeat = await handover.open_repeat(db, row)
            if repeat is None:
                await handover_card.open_card(db, row, result, handover_card.OWNER)
        tasks = list(await db.scalars(select(RoomTaskRow)))
        assert len(tasks) == 1
        assert tasks[0].status == "open"
        assert {ref["ref"] for ref in tasks[0].refs if ref["kind"] == "event"} == {
            "1", "2", "3", "4", "5", "6"}
        before = list(tasks[0].refs)
        assert await handover.open_repeat(db, rows[-1]) is not None
        assert tasks[0].refs == before
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_reply_never_suppresses_a_real_security_alarm(monkeypatch) -> None:
    from types import SimpleNamespace

    from vera_shared.inbox.runtime_rapid import handover

    send = AsyncMock(return_value=True)
    monkeypatch.setattr(handover, "raise_alarm", send)
    monkeypatch.setattr(handover, "alarm_facts", lambda row: {})
    monkeypatch.setattr(handover, "describe_alarm", lambda row, result: SimpleNamespace(
        description="Новая угроза", system="Telegram", action="Проверить"))
    result = {"_owner_reply_event": 2, "_dispatcher": {"reaction": "security_alert"}}
    row = {**incoming(), "received_at": utc_naive_now()}
    assert await handover.announce(AsyncMock(), row, result, "vera-inbox-1")
    send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("noise", ["message", "chat", "telegram_slot", "thread_id", "message_thread_id"])
async def test_unrelated_messages_do_not_evict_confirmed_reply(
    sqlite_db, noise: str,
) -> None:
    await seed(sqlite_db)
    reply = outgoing()
    now = utc_naive_now()
    noise_meta = {"reply_to_msg_id": 9999} if noise == "message" else {
        "chat_id" if noise == "chat" else noise: 201}
    await add(sqlite_db, *(event(
        ident, account=reply["account"], nature="my_intent",
        meta={**reply["meta"], "msg_id": ident + 1000,
              **noise_meta},
        at=now + timedelta(seconds=ident),
    ) for ident in range(3, 204)))
    async with sqlite_db() as db:
        assert await owner_reply.find(db, incoming()) == 2


@pytest.mark.asyncio
async def test_string_reply_reference_is_still_found(sqlite_db) -> None:
    from vera_shared.db.models import EventRow

    await seed(sqlite_db)
    async with sqlite_db() as db:
        reply = await db.get(EventRow, 2)
        reply.metadata_ = {**reply.metadata_, "reply_to_msg_id": "11"}
        await db.flush()
        assert await owner_reply.find(db, incoming()) == 2
