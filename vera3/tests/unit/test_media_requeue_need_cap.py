"""Доливка медиа берёт не больше недостающего числа строк, хотя запрос читает с запасом.

Запрос просит `need * 2` кандидатов: часть отсеет политика. Если все пришли годными, лишнее
обязано остаться как было. Чтобы тест упал, уберите срез `[:need]` в `top_up`
(vera_shared/media_requeue_top_up.py, строка с `take = [...]`).
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from vera_shared import chat_activity, media_requeue_rows, media_requeue_top_up
from vera_shared.db.models import EventRow

_T0 = datetime(2026, 8, 27, 9, 0)
NEED = 2


@pytest.fixture(autouse=True)
def _clean_cache():
    chat_activity.forget()
    yield
    chat_activity.forget()


async def _add_failure(get_session, chat_id: int) -> None:
    """Личный чат с неудачным распознаванием: политика пропускает, свежее — раньше."""
    async with get_session() as s:
        s.add(EventRow(
            source="telegram", source_event_id=f"tg:{chat_id}", category="message",
            content_text="[photo]", occurred_at=_T0 - timedelta(minutes=chat_id),
            triage_status="done",
            metadata_={"chat_id": chat_id, "chat_kind": "private", "media_kind": "photo",
                       "direction": "received", "media_recognition": "failed"}))


async def _statuses(get_session) -> list[str]:
    async with get_session() as s:
        rows = await s.scalars(select(EventRow).order_by(EventRow.id))
        return [r.triage_status for r in rows]


@pytest.mark.asyncio
async def test_top_up_takes_no_more_rows_than_missing(sqlite_db, monkeypatch):
    monkeypatch.setattr(media_requeue_rows, "get_session", sqlite_db)
    monkeypatch.setattr(chat_activity, "get_session", sqlite_db)
    monkeypatch.setattr(media_requeue_top_up, "TARGET", NEED)
    for chat_id in range(1, 2 * NEED + 1):  # запрос прочитает все четыре, годны все
        await _add_failure(sqlite_db, chat_id)

    was, added, rejected = await media_requeue_top_up.top_up(min_own=5, dry_run=False)

    assert (was, added, rejected) == (0, NEED, 0)
    assert sorted(await _statuses(sqlite_db)) == ["done"] * NEED + ["media_pending"] * NEED
