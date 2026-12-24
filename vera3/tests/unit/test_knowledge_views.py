"""Чтение событий для очереди знаний: текст закрытого, скрытого и неготового события не запрашивается."""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import event
from vera_shared.db import engine as engine_mod
from vera_shared.db.models import EventRow
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.intake_repo import load_views


async def _add(get_session, key: str, status: str = "done", board: str = "on") -> int:
    async with get_session() as s:
        row = EventRow(source="trello", source_event_id=key, account="me", content_text=f"text {key}",
                       occurred_at=datetime(2026, 12, 1), triage_status=status, metadata_={"board_id": board})
        s.add(row)
        await s.flush()
        return row.id


@pytest.mark.asyncio
async def test_only_open_and_ready_events_give_their_text(sqlite_db):
    keys = {"open": ("done", "on"), "closed": ("done", "off"), "hidden": ("hidden", "on"),
            "waiting": ("pending", "on")}
    rows = {key: await _add(sqlite_db, key, *extra) for key, extra in keys.items()}
    seen: list[tuple[str, str]] = []

    def remember(_conn, _cursor, statement, parameters, *_):
        seen.append((statement, str(parameters)))

    sync_engine = engine_mod._engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", remember)
    async with sqlite_db() as s:
        views = await load_views(s, rows.values(), lambda source, scope: (source, scope) == ("trello", "on"))
        assert [(v.event_id, v.text) for v in views if isinstance(v, EventView)] == [("open", "text open")]
        assert {v.row_id for v in views} == set(rows.values())
        first, second = seen
        assert not any(name in first[0] for name in ("content_text", "transcript_text", "triage_metadata"))
        assert "content_text" in second[0]

        seen.clear()
        assert not any(isinstance(v, EventView) for v in await load_views(s, rows.values(), lambda *_: False))
        assert len(seen) == 1, "при закрытом источнике запрос за текстом не уходит"
