"""SQL записи фактов памяти: поиск точного повтора и скрытая запись агента.

Решения (писать, обновлять, скрывать) принимает `remember.remember_fact`;
здесь только чтение и вставка строк.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events.visibility import HIDDEN_STATUS, hide_values
from vera_shared.memory.agent_memory import (
    AGENT_MEMORY_SOURCE,
    AGENT_WRITER,
    VERIFIED_KEY,
)
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

CLAUDE_SOURCE = "claude"


def content_hash(text: str) -> str:
    """Stable 16-char hash → source_event_id. Same text always dedupes."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


async def find_exact(text: str, sources: Sequence[str], *,
                     trusted: bool) -> tuple[int, str, str] | None:
    """(id, triage_status, source) записи памяти с тем же текстом.

    Видимая запись важнее скрытой. Доверенному писателю скрытый факт агента
    (ждёт решения владельца или отклонён) не мешает: такой текст он пишет
    сам, открыто. Недоверенному мешает любой повтор, и скрытый тоже.

    Сверяем текст, а не ключ строки: после правки факта ключ остаётся от прежнего текста."""
    async with get_session() as s:
        rows = (await s.execute(
            select(EventRow.id, EventRow.triage_status, EventRow.source)
            .where(EventRow.source.in_(tuple(sources)), EventRow.content_text == text)
            .order_by(EventRow.id))).all()
    found = [(r[0], r[1], r[2]) for r in rows]
    visible = [r for r in found if r[1] != HIDDEN_STATUS]
    if visible:
        return visible[0]
    if not trusted:
        return found[0] if found else None
    hidden_own = [r for r in found if r[2] == CLAUDE_SOURCE]
    return hidden_own[0] if hidden_own else None


async def text_of(event_id: int) -> str | None:
    async with get_session() as s:
        return (await s.execute(
            select(EventRow.content_text).where(EventRow.id == event_id))).scalar_one_or_none()


async def insert_fact_row(s: AsyncSession, text: str, sources: Sequence[str],
                          values: dict[str, Any], *, key: str,
                          trusted: bool) -> tuple[int, bool]:
    """(id, создана ли строка). Ключ занят тем же текстом — это повтор, записанный
    параллельно; занят строкой, чей текст уже поправили, — пишем под свободным ключом."""
    for candidate in (key, f"{key}:{uuid.uuid4().hex[:8]}"):
        event_id = (await s.execute(
            pg_insert(EventRow).values(**values, source_event_id=candidate)
            .on_conflict_do_nothing(index_elements=["source", "source_event_id"])
            .returning(EventRow.id))).scalar_one_or_none()
        if event_id is not None:
            return event_id, True
        raced = await find_exact(text, sources, trusted=trusted)
        if raced is not None:
            return raced[0], False
    raise RuntimeError("memory fact row was not written: both keys are taken")


async def insert_hidden(text: str, meta: dict[str, Any]) -> int:
    """Факт из недоверенного контекста: скрыт, пока владелец не подтвердит
    его на `/approvals` (`agent_memory.confirm_agent_memory`)."""
    status, triage_meta = hide_values("pending", None)
    async with get_session() as s:
        event_id, _created = await insert_fact_row(s, text, (AGENT_MEMORY_SOURCE,), {
            "source": AGENT_MEMORY_SOURCE,
            "account": "vera",
            "category": "fact",
            "content_text": text,
            "occurred_at": utc_naive_now(),
            "metadata_": {**meta, "written_by": AGENT_WRITER, VERIFIED_KEY: False},
            "triage_status": status,
            "triage_metadata": triage_meta,
        }, key=f"memory:{content_hash(text)}", trusted=False)
    log.info("agent memory %s saved hidden until owner confirms", event_id)
    return event_id
