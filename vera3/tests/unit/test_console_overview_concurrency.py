"""Сводка Пульта берёт не больше READ_CONCURRENCY соединений разом, ответ прежний."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from dashboard.console import overview as overview_module
from vera_shared.db.models_room import RoomTaskRow as Task

pytestmark = pytest.mark.asyncio


async def test_overview_reads_at_most_three_at_once(sqlite_db, monkeypatch):
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id="t1", title="one", created_by="codex", status="open"))
    baseline = await overview_module.overview()

    real = overview_module.get_session
    state = {"open": 0, "peak": 0, "total": 0}

    @asynccontextmanager
    async def counted():
        state["open"] += 1
        state["total"] += 1
        state["peak"] = max(state["peak"], state["open"])
        try:
            await asyncio.sleep(0.01)  # чтения перекрываются, если им позволить
            async with real() as s:
                yield s
        finally:
            state["open"] -= 1

    monkeypatch.setattr(overview_module, "get_session", counted)
    report = await overview_module.overview()

    assert overview_module.READ_CONCURRENCY == 3
    assert state["total"] == 9  # восемь чтений и _tasks; регистрации читает общий с «Агентами» снимок
    assert 2 <= state["peak"] <= overview_module.READ_CONCURRENCY
    assert report.model_dump(exclude={"generated_at"}) == baseline.model_dump(
        exclude={"generated_at"})
