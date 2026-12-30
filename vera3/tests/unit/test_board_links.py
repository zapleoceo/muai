"""Связи карточек с сервера: зависимости в обе стороны, пачка и запрет называть чужое (docs/console-board-cards.md)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.console.queue_view import board_view, task_card
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _add(db, *rows: dict) -> None:
    now = utc_naive_now()
    async with db() as s:
        for i, row in enumerate(rows):
            s.add(RoomTaskRow(**{"room": "main", "title": f"Карточка {row['task_id']}", "created_by": "codex", "status": "open",
                                 "project": "Demo", "created_at": now - timedelta(minutes=60 - i), **row}))
            s.add(RoomTaskEventRow(room="main", task_id=row["task_id"], kind="created", agent="codex", at=now))
        await s.commit()


async def _links(task_id: str) -> list[tuple[str, str, str]]:
    card = await task_card("main", task_id)
    assert card
    return [(link.relation, link.task_id, link.status) for link in card.linked]


async def test_open_card_names_both_sides_and_finished_ones(sqlite_db):
    await _add(sqlite_db, {"task_id": "base", "status": "done"}, {"task_id": "mid", "depends_on": ["base", "mid", "gone"]},
               {"task_id": "top", "depends_on": ["mid"]}, {"task_id": "alone"}, {"task_id": "mid-2", "depends_on": ["mid-3"]})
    assert await _links("mid") == [("needs", "base", "done"), ("blocks", "top", "open")]
    assert await _links("base") == [("blocks", "mid", "open")]
    assert await _links("alone") == []


async def test_board_tells_open_dependencies_and_keeps_the_answer_small(sqlite_db):
    await _add(sqlite_db, {"task_id": "base", "status": "done"}, {"task_id": "mid", "depends_on": ["base"]},
               {"task_id": "top", "depends_on": ["mid"]})
    items = {item.task_id: item.model_dump(mode="json") for item in (await board_view()).items}
    detail = await task_card("main", "top")
    assert detail and items["top"]["task_number"] == detail.task_number
    assert items["top"]["task_number"] != items["mid"]["task_number"]
    assert items["top"]["depends_on"] == ["mid"]
    for name in ("depends_on", "batch_id", "progress_at"):  # пустого поля в ответе нет
        assert name not in items["mid"], name


async def test_a_card_of_another_area_is_not_named(sqlite_db, monkeypatch):
    monkeypatch.setattr("dashboard.console.waits.area_of", lambda card, rules: card.project)
    await _add(sqlite_db, {"task_id": "mine", "depends_on": ["theirs"]}, {"task_id": "theirs", "project": "Other"})
    assert await _links("mine") == [] and await _links("theirs") == []
    items = {item.task_id: item for item in (await board_view()).items}
    assert items["mine"].depends_on is None
