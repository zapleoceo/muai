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

from sqlalchemy import ColumnElement, func, select
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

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
SUPERSEDED_STATUS = "superseded"
SKIPPED_STATUSES = (HIDDEN_STATUS, SUPERSEDED_STATUS)
#: Чьи факты — память владельца (`events.account`, пусто — запись подключённого агента).
#: Строка с другим значением неизвестно чья: с ней не сравниваем и в модель её не отдаём.
OWNER_ACCOUNTS = ("", "vera", "dima")


def content_hash(text: str) -> str:
    """Stable 16-char hash → source_event_id. Same text always dedupes."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


def of_owner() -> ColumnElement[bool]:
    return func.coalesce(EventRow.account, "").in_(OWNER_ACCOUNTS)


def is_owner_fact(row: EventRow, sources: Sequence[str]) -> bool:
    """То же условие для строки под блокировкой: её могли переклассифицировать после чтения."""
    return row.source in sources and (row.account or "") in OWNER_ACCOUNTS


async def lock_facts(s: AsyncSession) -> None:
    """Записи фактов идут по очереди до конца транзакции: сверка точного
    повтора и вставка неделимы, два одинаковых факта одновременно не появятся."""
    if s.bind.dialect.name == "postgresql":
        await s.execute(sa_text("SELECT pg_advisory_xact_lock(hashtextextended('memory_facts', 0))"))


async def find_exact(s: AsyncSession, text: str, sources: Sequence[str], *,
                     trusted: bool) -> tuple[int, str] | None:
    """(id, triage_status) записи памяти владельца с тем же текстом.

    Видимая запись важнее скрытой. Доверенному писателю скрытый факт агента
    (ждёт решения владельца или отклонён) не мешает: такой текст он пишет
    сам, открыто. Недоверенному мешает любой повтор, и скрытый тоже.

    Сверяем текст, а не ключ строки: после правки факта ключ остаётся от прежнего
    текста. `superseded` — не повтор: поиск его не видит, а запись, на которую он
    ссылается, могла с тех пор измениться."""
    rows = (await s.execute(
        select(EventRow.id, EventRow.triage_status, EventRow.source)
        .where(EventRow.source.in_(tuple(sources)), of_owner(),
               EventRow.content_text == text, EventRow.triage_status != SUPERSEDED_STATUS)
        .order_by(EventRow.id))).all()
    visible = [r for r in rows if r[1] != HIDDEN_STATUS]
    hidden = [r for r in rows if not trusted or r[2] == CLAUDE_SOURCE]
    found = visible or hidden
    return (found[0][0], found[0][1]) if found else None


async def insert_fact_row(s: AsyncSession, values: dict[str, Any], *, key: str) -> int:
    """Вызывается под `lock_facts` после `find_exact`. Ключ может быть занят строкой,
    чей текст уже поправили, — тогда пишем под свободным ключом."""
    for candidate in (key, f"{key}:{uuid.uuid4().hex[:8]}"):
        event_id = (await s.execute(
            pg_insert(EventRow).values(**values, source_event_id=candidate)
            .on_conflict_do_nothing(index_elements=["source", "source_event_id"])
            .returning(EventRow.id))).scalar_one_or_none()
        if event_id is not None:
            return event_id
    raise RuntimeError("memory fact row was not written: both keys are taken")


async def insert_hidden(s: AsyncSession, text: str, meta: dict[str, Any]) -> int:
    """Факт из недоверенного контекста: скрыт, пока владелец не подтвердит
    его на `/approvals` (`agent_memory.confirm_agent_memory`)."""
    status, triage_meta = hide_values("pending", None)
    event_id = await insert_fact_row(s, {
        "source": AGENT_MEMORY_SOURCE,
        "account": "vera",
        "category": "fact",
        "content_text": text,
        "occurred_at": utc_naive_now(),
        "metadata_": {**meta, "written_by": AGENT_WRITER, VERIFIED_KEY: False},
        "triage_status": status,
        "triage_metadata": triage_meta,
    }, key=f"memory:{content_hash(text)}")
    log.info("agent memory %s saved hidden until owner confirms", event_id)
    return event_id
