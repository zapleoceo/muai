"""Единый вход «запомни»: любая запись факта в память Веры идёт через `remember_fact`.

Шлюз (`POST /v1/memory/remember`, прежний `/v1/claude/remember`), MCP-инструмент
`remember` и агент поиска (`memory.remember`) зовут одну эту функцию:

1. Точный повтор — тот же текст среди фактов памяти (`claude`, `vera_memory`) —
   не пишем, возвращаем найденную запись.
2. Похожее ищем среди ВСЕХ видимых фактов памяти, без срока давности.
   Сходство ≥ `AMBIGUOUS_THRESHOLD` и те же слова — обновляем текст. Слова другие —
   решает модель (`judge`): «то же» — обновляем, «другое» или отказ модели —
   простая запись нового факта.
3. Иначе — новая запись.

Недоверенный писатель (агент поиска читает чужие письма и чаты) видимые факты
не правит и модель не зовёт: его запись ложится скрытой до подтверждения
владельцем (`agent_memory`). Пересказы входящих событий сюда не пишутся.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.vectors import VEC_TYPE, as_pg_vector, embedding_upsert
from vera_shared.events import edit as event_edit
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.llm.client import LLMCallFailed, embed
from vera_shared.memory import judge
from vera_shared.memory.agent_memory import AGENT_MEMORY_SOURCE
from vera_shared.memory.store import (
    CLAUDE_SOURCE,
    content_hash,
    find_exact,
    insert_hidden,
    text_of,
)
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

AMBIGUOUS_THRESHOLD = 0.80
MEMORY_SOURCES = (CLAUDE_SOURCE, AGENT_MEMORY_SOURCE)
_SKIPPED_STATUSES = (HIDDEN_STATUS, "superseded")

Kind = Literal["fact", "decision", "todo", "preference"]
Reason = Literal["exact", "semantic", "updated", None]
_content_hash = content_hash


@dataclass
class RememberOutcome:
    event_id: int | None
    deduped: bool
    dedup_reason: Reason = None
    similar_event_id: int | None = None
    similarity: float | None = None
    unhidden: bool = False
    hidden: bool = False
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None


WrittenHook = Callable[[AsyncSession, RememberOutcome], Awaitable[None]]


async def _find_semantic_neighbour(
    text: str,
) -> tuple[list[float] | None, tuple[int, float] | None]:
    """(q_vec, (id, сходство)) ближайшего видимого факта памяти при сходстве ≥
    `AMBIGUOUS_THRESHOLD`, иначе (q_vec, None); (None, None) — эмбеддинг недоступен.
    q_vec отдаём вызывающему: он пишет его сразу (иначе «слепое окно» до триажа)."""
    try:
        vectors = await embed(text)
    except LLMCallFailed as e:
        log.warning("semantic dedup skipped — embed failed: %s", e)
        return None, None
    if not vectors:
        return None, None
    q_vec = vectors[0]
    sources = ", ".join(f"'{s}'" for s in MEMORY_SOURCES)
    skipped = ", ".join(f"'{s}'" for s in _SKIPPED_STATUSES)
    async with get_session() as s:
        # Без срока давности. «+ 0» в сортировке намеренно уводит запрос с общего
        # ANN-индекса: он вернул бы ближайших среди ВСЕХ событий и отфильтровал
        # бы их до пустоты, а фактов памяти мало — точный перебор дешевле.
        row = (await s.execute(sa_text(f"""
            SELECT e.id, 1 - (ee.embedding_vec <=> CAST(:q AS {VEC_TYPE})) AS sim
            FROM events e
            JOIN event_embeddings ee ON ee.event_id = e.id
            WHERE e.source IN ({sources}) AND e.triage_status NOT IN ({skipped})
            ORDER BY (ee.embedding_vec <=> CAST(:q AS {VEC_TYPE})) + 0
            LIMIT 1
        """), {"q": as_pg_vector(q_vec)})).first()
    best = None if row is None else (row[0], float(row[1]))
    if best is not None and best[1] >= AMBIGUOUS_THRESHOLD:
        return q_vec, best
    return q_vec, None


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


async def _is_same(text: str, neighbour: tuple[int, float]) -> bool:
    # Близкий вектор не доказывает тождество: «телефон Анны» и «телефон Ольги» почти совпадают.
    old = await text_of(neighbour[0])
    if old is None:
        return False
    return _words(old) == _words(text) or await judge.same_fact(text, old) is True


def _metadata(kind: str, context: str | None, tags: list[str] | None) -> dict[str, Any]:
    meta: dict[str, Any] = {"kind": kind}
    if context:
        meta["context"] = context
    if tags:
        meta["tags"] = tags
    return meta


async def remember_fact(text: str, kind: Kind = "fact",
                        context: str | None = None,
                        tags: list[str] | None = None, *,
                        on_written: WrittenHook | None = None,
                        trusted: bool = True,
                        confidence: float | None = None) -> RememberOutcome:
    """`on_written` вызывается в ТОЙ ЖЕ транзакции, что и запись (новая строка,
    обновление похожей или возврат из скрытия), но не при точном дубле: запись
    журнала MCP либо появляется вместе с фактом, либо не появляется вовсе.
    `trusted=False` — факт из недоверенного контекста, ложится скрытым."""
    text = text.strip()
    exact = await find_exact(text, MEMORY_SOURCES, trusted=trusted)
    if exact is not None:
        event_id, status, source = exact
        if trusted and status == HIDDEN_STATUS and source == CLAUDE_SOURCE:
            return await _revive(event_id, on_written)
        log.info("remember: exact dedup hit, event=%s", event_id)
        return RememberOutcome(event_id, True, "exact")
    if not trusted:
        meta = _metadata(kind, context, tags)
        if confidence is not None:
            meta["confidence"] = confidence
        event_id = await insert_hidden(text, meta)
        return RememberOutcome(event_id, False, hidden=True)

    q_vec, neighbour = await _find_semantic_neighbour(text)
    meta = _metadata(kind, context, tags)
    if neighbour is not None and await _is_same(text, neighbour):
        updated = await _update(neighbour, text, meta, q_vec, on_written)
        if updated is not None:
            return updated
        return await _insert(text, kind, meta, q_vec, on_written, superseded_by=neighbour)
    return await _insert(text, kind, meta, q_vec, on_written)


async def _revive(event_id: int, on_written: WrittenHook | None) -> RememberOutcome:
    """Повторный remember текста, который скрыли (в т.ч. откатом remember):
    без этого он молча ничего не делал бы. Возврат из скрытия — тоже в журнал."""
    async with get_session() as s:
        await event_edit.set_hidden(s, event_id, hidden=False)
        outcome = RememberOutcome(event_id, True, "exact", unhidden=True)
        if on_written is not None:
            await on_written(s, outcome)
    log.info("remember: hidden event=%s unhidden by repeated remember", event_id)
    return outcome


async def _update(neighbour: tuple[int, float], text: str, meta: dict[str, Any],
                  q_vec: list[float] | None,
                  on_written: WrittenHook | None) -> RememberOutcome | None:
    """Похожая запись получает новый текст; прежний остаётся в снимке `before`.
    None — запись сейчас занята воркером, тогда пишем новую рядом."""
    event_id, sim = neighbour
    async with get_session() as s:
        try:
            before, after = await event_edit.update_event(
                s, event_id, content_text=text, metadata_patch=meta)
        except event_edit.EventBusy:
            log.info("remember: similar event=%s is busy — writing alongside", event_id)
            return None
        if q_vec is not None:
            await _write_vector(s, event_id, q_vec)
        outcome = RememberOutcome(event_id, True, "updated", event_id, sim,
                                  before=before, after=after)
        if on_written is not None:
            await on_written(s, outcome)
    log.info("remember: event=%s updated (similarity %.3f)", event_id, sim)
    return outcome


async def _insert(text: str, kind: str, meta: dict[str, Any], q_vec: list[float] | None,
                  on_written: WrittenHook | None, *,
                  superseded_by: tuple[int, float] | None = None) -> RememberOutcome:
    src_id = content_hash(text)
    values: dict[str, Any] = {
        "source": CLAUDE_SOURCE, "source_event_id": src_id, "category": kind,
        "content_text": text, "metadata_": meta,
        "occurred_at": utc_naive_now(), "triage_status": "pending",
    }
    if superseded_by is not None:
        values["triage_status"] = "superseded"
        values["triage_metadata"] = {"superseded_by": superseded_by[0],
                                     "similarity": superseded_by[1]}
    async with get_session() as s:
        event_id = (await s.execute(
            pg_insert(EventRow).values(**values)
            .on_conflict_do_nothing(index_elements=["source", "source_event_id"])
            .returning(EventRow.id)
        )).scalar_one_or_none()
        if event_id is None:
            raced = await find_exact(text, MEMORY_SOURCES, trusted=True)
            return RememberOutcome(raced[0] if raced else None, True, "exact")
        if superseded_by is not None:
            outcome = RememberOutcome(event_id, True, "semantic", *superseded_by)
        else:
            outcome = RememberOutcome(event_id, False)
            if q_vec is not None:
                await _write_vector(s, event_id, q_vec)
        if on_written is not None:
            await on_written(s, outcome)
    log.info("remember: event=%s kind=%s dedup=%s", event_id, kind, outcome.dedup_reason)
    return outcome


async def _write_vector(s: AsyncSession, event_id: int, q_vec: list[float]) -> None:
    """Вектор, уже посчитанный для дедупа, — сразу в event_embeddings."""
    # Отдельная точка сохранения: отказ записи вектора не должен терять сам
    # факт. Событие останется без вектора, его подберёт цикл доэмбеддинга
    # brain-triage (reembed). Так факт переживает и окно накатки миграций
    # эмбеддингов, где схема колонки на мгновение расходится с кодом.
    stmt, params = embedding_upsert(event_id, q_vec)
    try:
        async with s.begin_nested():
            await s.execute(stmt, params)
    except DBAPIError as e:
        log.warning("remember: вектор события %s не записан (%s) — доэмбеддит reembed",
                    event_id, type(e).__name__)
