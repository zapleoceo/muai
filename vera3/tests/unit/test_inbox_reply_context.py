"""Synthetic Telegram events through the inbox store, dispatcher and Room. No network calls."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard.console.inbox import context, dispatch, repo, worker
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.telegram_peer import reply_metadata

# Путь отката: пакетный разбор worker.tick (INBOX_TRIAGE=legacy).
pytestmark = [pytest.mark.asyncio, pytest.mark.inbox_legacy]


def telegram(ident, mid, *, account="userbot", project="personal", **meta):
    return event(ident, account=account, project=project,
                 meta={"chat_type": "user", "chat_id": 17, "msg_id": mid, **meta})


async def test_reply_in_single_batch_and_replayed_decision(sqlite_db, monkeypatch):
    await worker.configure(True)
    parent = telegram(11, 731)
    parent.source_event_id = "tg:17:731"
    header = SimpleNamespace(reply_to_msg_id=731)
    child = telegram(12, 739, **reply_metadata(SimpleNamespace(reply_to=header)))
    child.source_event_id = "tg:17:739"
    child.occurred_at = parent.occurred_at + timedelta(seconds=1)
    await add(sqlite_db, parent, child)
    packets = []

    async def decide(**kwargs):
        packet = json.loads(kwargs["messages"][1]["content"])
        packets.append(packet)
        return json.dumps({"items": [{"confidence": 0.97, "id": r["id"], "action": "fact_to_card", "card": r["reply_to"]} if r["reply_to"]
                                     else {"confidence": 0.97, "id": r["id"], "action": "new_task", "route": "reply"}
                                     for r in packet["inputs"]]}), {}

    monkeypatch.setattr(dispatch, "chat_async", decide)
    await worker.tick()
    await worker.tick()
    assert len(packets) == 1
    assert [(r["id"], r["reply_to"]) for r in packets[0]["inputs"]] == [(11, None), (12, 11)]
    assert not any(r["context"] for r in packets[0]["inputs"])
    await dispatch.process(list(reversed(await repo.events())))
    assert await dispatch.enqueue(12) == await dispatch.enqueue(11)
    assert {r["id"]: r["task_id"] for r in await st.rows(repo.RECEIPT)} == {
        "11": "vera-inbox-11", "12": "vera-inbox-11"}
    async with sqlite_db() as db:
        assert (await db.scalars(select(RoomTaskRow))).one().task_id == "vera-inbox-11"


async def test_reply_in_current_or_previous_batch_respects_boundaries(sqlite_db):
    await add(sqlite_db, telegram(1, 71), telegram(2, 72, account="other"),
              telegram(3, 73, chat_id=18), telegram(4, 74, chat_type="chat"),
              telegram(5, 75, project="itstep"), telegram(6, 76, chat_type=None),
              telegram(7, 77, chat_type="chat", chat_id=-17),
              *(telegram(100 + mid, 1000 + mid, reply_to_msg_id=mid) for mid in range(71, 77)),
              telegram(177, 1077, chat_type="chat", reply_to_msg_id=77),
              telegram(178, 1078, reply_to_msg_id=71, external_reply=True),
              telegram(179, 1079, reply_to_msg_id=1079))
    original = await dispatch.enqueue(1)
    rows = await repo.events()
    for batch in (rows, [r for r in rows if r["id"] > 100]):
        packet, links = await context.packet(batch)
        assert {i["id"]: i["reply_to"] for i in packet["inputs"] if i["id"] > 100} == {
            171: 1, 172: None, 173: None, 174: None, 175: None, 176: None,
            177: 7, 178: None, 179: None}
        if len(batch) < len(rows):
            assert links == {1: original["task_id"]}


async def test_only_valid_unique_telegram_ids_can_match(sqlite_db):
    await add(sqlite_db, telegram(10, 1), telegram(11, True), telegram(12, 77), telegram(13, 77),
              telegram(14, "93"), telegram(15, -2), telegram(16, 96.0),
              *(telegram(i, i + 300, reply_to_msg_id=value)
                for i, value in enumerate((True, 1.0, 77, "93", -2, 96, 0, "tg:17:1", 10), start=30)))
    rows = await repo.events()
    for batch in (rows, [r for r in rows if r["id"] >= 30]):
        packet, _ = await context.packet(batch)
        assert all(i["reply_to"] is None for i in packet["inputs"])


async def test_private_bot_dialog_uses_only_owner_messages(sqlite_db):
    meta = {"role": "user", "private": True, "chat_id": 17}
    await add(sqlite_db, telegram(20, 60),
              *(event(n, source="vera_chat", account="chat:17", meta={**meta, "msg_id": 60 + n, **extra})
                for n, extra in enumerate(({}, {"role": "vera"}, {"private": False},
                                           {"reply_to_msg_id": 61}, {"reply_to_msg_id": 62},
                                           {"reply_to_msg_id": 63}, {"reply_to_msg_id": 60}), 1)))
    rows = await repo.events()
    for batch in (rows, [r for r in rows if r["source"] == "vera_chat" and r["id"] >= 4]):
        packet, _ = await context.packet(batch)
        assert {i["id"]: i["reply_to"] for i in packet["inputs"] if 4 <= i["id"] <= 7} == {
            4: 1, 5: None, 6: None, 7: None}
