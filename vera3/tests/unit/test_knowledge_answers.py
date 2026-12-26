"""Ответ на вопрос (#617): связь берётся из самого сообщения. Несвязанное «да» остаётся болтовнёй."""
from __future__ import annotations

from datetime import datetime

import pytest
from vera_shared.db.models import EventRow
from vera_shared.knowledge.answers import answering_rows, parent_event_id
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.planner import plan_batch

NOW = datetime(2026, 12, 25)


async def _say(get_session, number: int, text: str, reply: int | None = None, *, chat: int = 7,
               status: str = "done", **meta) -> int:
    async with get_session() as s:
        row = EventRow(source="vera_chat", source_event_id=f"tg:{chat}:{number}", account="me", content_text=text,
                       occurred_at=NOW, triage_status=status,
                       metadata_={"msg_id": number, "reply_to_msg_id": reply, **meta})
        s.add(row)
        await s.flush()
        return row.id


@pytest.mark.asyncio
async def test_only_a_reply_to_a_question_is_an_answer(sqlite_db):
    await _say(sqlite_db, 1, "Едем в четверг?")
    await _say(sqlite_db, 2, "Едем в четверг.")
    await _say(sqlite_db, 3, "Скрытый вопрос?", status="hidden")
    related = await _say(sqlite_db, 10, "Да", 1)
    others = [await _say(sqlite_db, 11, "Да", 2), await _say(sqlite_db, 12, "Да"),
              await _say(sqlite_db, 13, "Да", 1, chat=8), await _say(sqlite_db, 14, "Да", 3),
              await _say(sqlite_db, 15, "Да", 1, external_reply=True)]
    rows = [related, *others]
    async with sqlite_db() as s:
        views = await load_views(s, rows, lambda *_: True)
        assert all(isinstance(v, EventView) for v in views)
        answers = await answering_rows(s, views)
    assert answers == {related}
    for found, expected in ((answers, ["answer", *["yes_no"] * 5]), (frozenset(), ["yes_no"] * 6)):
        planned = plan_batch(rows, views, [], lambda *_: True, NOW, found).items
        assert sorted(item.reason for item in planned) == expected


@pytest.mark.parametrize(("meta", "parent"), [
    ({"in_thread": True, "thread_ts": "1.1"}, "C1:1.1"), ({"in_thread": False, "thread_ts": "1.2"}, None),
    ({"in_thread": True, "thread_ts": None}, None), ({}, None)])
def test_a_slack_reply_points_to_the_root_of_its_thread(meta, parent):
    view = EventView(row_id=1, source="slack", account="me", event_id="C1:1.2", status="done", occurred_at=NOW,
                     text="Да", metadata={"channel_id": "C1", "ts": "1.2", **meta})
    assert parent_event_id(view) == parent
