"""Отметка говорит то, что случилось: предложение не передача, остановка не возврат в очередь."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from dashboard.console.desktop_gantt import desktop_gantt
from dashboard.console.gantt_marks import BY_DATA, UNSAID, marks_of
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.timeutil import utc_naive_now

NOW = datetime(2026, 12, 25)
START, STOP = {"session_run": {"state": "start", "stage": "work"}}, "stop"


@pytest.mark.parametrize(("kind", "data", "expected"), [
    ("handoff_accept", {"from": "dot"}, ("hand", "принял переданную задачу")),
    ("handoff_offer", {"action": "offer"}, ("note", "предложил передать задачу")),
    ("handoff_offer", {"action": "cancel"}, ("note", "отменил предложение передать")),
    ("handoff_offer", {"action": "decline"}, ("note", "отказался принять задачу")),
    ("handoff_offer", None, ("note", "изменил предложение о передаче")),
    ("released", {"status": "open"}, ("note", "вернул задачу в очередь")),
    ("released", {"status": "blocked"}, ("ask", "остановил задачу, нужна помощь")),
    ("released", None, ("note", "освободил задачу")),
])
def test_the_mark_follows_the_data(kind, data, expected):
    mark, = marks_of([SimpleNamespace(kind=kind, data=data, at=NOW, agent="codex", session=None)], NOW, NOW + timedelta(days=1))
    assert (mark.kind, mark.label) == expected
    assert set(BY_DATA) == set(UNSAID)


async def _seed(sqlite_db, key: str, events: list) -> None:
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id=key, title=key, created_by="codex", status="open", created_at=now, updated_at=now))
        await db.flush()
        last = None
        for minutes, kind, agent, fence, data in events:
            if data == STOP:  # конец ссылается на отметку начала
                data = {"session_run": {"state": "stop", "stage": "work", "run_id": str(last.id)}}
            last = Event(room="main", task_id=key, kind=kind, at=now - timedelta(minutes=minutes), agent=agent, session=agent,
                         fencing_token=fence, data=data)
            db.add(last)
            await db.flush()
        await db.commit()


@pytest.mark.asyncio
async def test_an_offer_gives_no_work_until_the_receiver_starts(sqlite_db):
    """Предложение, истечение, приём другим, измеренная работа, проверка, остановка."""
    await _seed(sqlite_db, "handed", [
        (100, "claimed", "claude", 1, None), (90, "handoff_offer", "claude", 1, {"action": "offer", "to": "dot"}),
        (80, "lease_expired", "claude", 1, None), (75, "claimed", "claude", 2, None),
        (72, "handoff_offer", "claude", 2, {"action": "offer", "to": "codex"}),
        (70, "handoff_accept", "codex", 3, {"from": "claude"}),
        (50, "metadata_updated", "codex", 3, START), (30, "metadata_updated", "codex", 3, STOP),
        (20, "review", "codex", 3, None), (10, "released", "codex", 3, {"status": "blocked"})])
    lane, = (await desktop_gantt()).items
    assert [(mark.kind, mark.agent) for mark in lane.marks] == [
        ("take", "claude"), ("note", "claude"), ("note", "claude"), ("take", "claude"), ("note", "claude"),
        ("hand", "codex"), ("check", "codex"), ("ask", "codex")]
    work, = (bar for bar in lane.bars if bar.kind == "work")
    assert work.agent == "codex" and work.end - work.start == timedelta(minutes=20)
    assert not [bar for bar in lane.bars if bar.agent == "dot"]


@pytest.mark.asyncio
async def test_a_hidden_card_keeps_the_same_meaning(sqlite_db):
    await _seed(sqlite_db, "SIN-123", [
        (30, "handoff_offer", "claude", 1, {"action": "cancel"}), (20, "released", "claude", 1, {"status": "blocked"})])
    assert [(mark.kind, mark.label) for mark in (await desktop_gantt()).loose] == [
        ("note", "отменил предложение передать (рабочая задача)"), ("ask", "остановил задачу, нужна помощь (рабочая задача)")]
