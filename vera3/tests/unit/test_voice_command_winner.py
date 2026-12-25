"""`voice_commands._winner`: повтор поручения, которое успел записать параллельный вызов.

Последовательный повтор отвечает ещё на предпроверке строки очереди и до `_winner`
не доходит (это закреплено в `tests/event_writer_cases.py`). Здесь — гонка: оба
вызова прошли предпроверку, событие первым вставил соперник, и ON CONFLICT
отдал None. Соперника изображает подменённый `add_event`: он пишет событие и
строку очереди в той же сессии, как это сделала бы чужая транзакция.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from vera_shared import voice_commands
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.ingest.writer import add_event

AT = datetime(2026, 12, 26, 10, 0)


async def _count(model: Any) -> int:
    async with get_session() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


@pytest.mark.asyncio
async def test_parallel_repeat_returns_the_winners_event(sqlite_db, monkeypatch):
    won: dict[str, int] = {}

    async def rival_wrote_first(s, spec):
        won["event_id"] = await add_event(s, spec)
        s.add(VoiceCommandRow(command_id=spec["source_event_id"], event_id=won["event_id"],
                              instruction="купи хлеб", spoken_at=AT))
        await s.flush()
        return None

    monkeypatch.setattr(voice_commands, "add_event", rival_wrote_first)
    got = await voice_commands.create_command("vc-race", "купи хлеб", AT,
                                              app="chrome", window_title="Meet")
    assert got == (won["event_id"], True)
    assert await _count(EventRow) == 1 and await _count(VoiceCommandRow) == 1


@pytest.mark.asyncio
async def test_event_without_its_queue_row_is_an_error(sqlite_db, monkeypatch):
    """Событие есть, строки очереди нет — поручение без ответа; молча не проглатываем."""
    async def conflict(s, spec):
        return None

    monkeypatch.setattr(voice_commands, "add_event", conflict)
    with pytest.raises(RuntimeError):
        await voice_commands.create_command("vc-lost", "купи хлеб", AT,
                                            app="chrome", window_title="Meet")
