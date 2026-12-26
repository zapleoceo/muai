"""Владелец ответил на просьбу, за сутки её никто не взял: карточка снова в очереди, без прежнего держателя."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.room.transitions import HOLDER
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.return_card import return_to_agents

ROOM, CARD = "main", "help-return"


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_an_answered_request_nobody_took_goes_back_to_the_queue_once():
    old = utc_naive_now() - timedelta(days=2)
    async with get_session() as s:
        s.add(RoomTaskRow(
            room=ROOM, task_id=CARD, title="Просьба", project="muai", created_by="claude", owner="codex",
            status="in_progress", fencing_token=1, lease_holder="codex", lease_until=old, holder_session="s",
            holder_account="a", holder_instance="i", holder_epoch=1, next_checkpoint_at=old))

    assert await return_to_agents(ROOM, CARD, 7)
    assert await return_to_agents(ROOM, CARD, 7)

    async with get_session() as s:
        row = await s.get(RoomTaskRow, (ROOM, CARD))
        assert row.status == "open" and row.owner is None
        assert {name: getattr(row, name) for name in HOLDER} == dict.fromkeys(HOLDER)
        events = list(await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == CARD, RoomTaskEventRow.kind == "unblocked")))
        assert [e.data["action"] for e in events] == ["returned_after_answer"]
        sent = await s.scalar(select(RoomMessageRow).where(RoomMessageRow.message_id == f"{CARD}-returned-7"))
        assert sent.status == "request" and CARD in sent.body
