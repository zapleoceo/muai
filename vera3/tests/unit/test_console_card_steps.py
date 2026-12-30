"""Пульт: шаги карточки приходят с доской и с открытой карточкой, у карточки без шагов поля нет."""
from __future__ import annotations

import pytest
from dashboard.console.queue_view import board_view, task_card
from test_board_links import _add

pytestmark = pytest.mark.asyncio
STEPS = [{"text": "Колонка", "done": True, "ref": "https://github.com/zapleoceo/muai/pull/7"},
         {"text": "Пульт, token=abcdef123456", "done": False}]


async def test_steps_come_with_the_board_and_the_open_card(sqlite_db):
    await _add(sqlite_db, {"task_id": "big", "steps": STEPS}, {"task_id": "small"})
    items = {item.task_id: item.model_dump(mode="json") for item in (await board_view()).items}
    assert "steps" not in items["small"]
    first, second = items["big"]["steps"]
    assert first == {"text": "Колонка", "done": True, "ref": STEPS[0]["ref"]}
    assert second["done"] is False and "abcdef123456" not in second["text"] and second["text"].startswith("Пульт")
    card = await task_card("main", "big")
    assert card and card.model_dump(mode="json")["item"]["steps"] == items["big"]["steps"]
