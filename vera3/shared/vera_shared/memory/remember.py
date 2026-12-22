"""Единый вход «запомни»: любая запись факта в память Веры идёт через `remember_fact`.

Шлюз (`POST /v1/memory/remember`, прежний `/v1/claude/remember`), MCP-инструмент
`remember` и агент поиска (`memory.remember`) зовут одну эту функцию:

1. Точный повтор — тот же текст среди фактов той же области — не пишем,
   возвращаем найденную запись.
2. Похожее ищем среди видимых фактов той же области, без срока давности.
   Сходство ≥ `AMBIGUOUS_THRESHOLD` и те же слова — обновляем текст. Слова другие —
   решает модель (`judge`, если области она разрешена): «то же» — обновляем, «другое» или отказ модели —
   простая запись нового факта.
3. Иначе — новая запись.

Область (`scope`) — имя клиента, которое сервер взял из проверенного ключа; лежит в
`events.account`. Факты разных областей не сравниваются и не правят друг друга.
Без области запись отклоняется.

Сверка и запись идут под блокировкой области в одной транзакции; эмбеддинг и
модель зовутся до неё, поэтому под блокировкой повтор и кандидат проверяются заново.

Недоверенный писатель (агент поиска читает чужие письма и чаты) видимые факты
не правит и модель не зовёт: его запись ложится скрытой до подтверждения
владельцем (`agent_memory`). Пересказы входящих событий сюда не пишутся.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.vectors import embedding_upsert
from vera_shared.events import edit as event_edit
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.memory.agent_memory import AGENT_MEMORY_SOURCE
from vera_shared.memory.neighbour import Neighbour, find_neighbour, is_same
from vera_shared.memory.store import (
    CLAUDE_SOURCE,
    SKIPPED_STATUSES,
    SUPERSEDED_STATUS,
    find_exact,
    insert_fact_row,
    insert_hidden,
    lock_scope,
    scope_key,
)
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

MEMORY_SOURCES = (CLAUDE_SOURCE, AGENT_MEMORY_SOURCE)
_UNKNOWN_SCOPES = ("", "unknown")

Kind = Literal["fact", "decision", "todo", "preference"]
Reason = Literal["exact", "semantic", "updated", None]


class UnknownScope(ValueError):
    def __init__(self) -> None:
        super().__init__("memory scope is unknown: the fact was not written")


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
                        scope: str,
                        on_written: WrittenHook | None = None,
                        trusted: bool = True,
                        confidence: float | None = None) -> RememberOutcome:
    """`on_written` вызывается в ТОЙ ЖЕ транзакции, что и запись (новая строка,
    обновление похожей или возврат из скрытия), но не при точном дубле: запись
    журнала MCP либо появляется вместе с фактом, либо не появляется вовсе.
    `trusted=False` — факт из недоверенного контекста, ложится скрытым."""
    if scope.strip() in _UNKNOWN_SCOPES:
        raise UnknownScope
    text = text.strip()
    meta = _metadata(kind, context, tags)
    async with get_session() as s:
        await lock_scope(s, scope)
        repeat = await _repeat(s, text, scope, on_written, trusted=trusted)
        if repeat is not None:
            return repeat
        if not trusted:
            if confidence is not None:
                meta["confidence"] = confidence
            return RememberOutcome(await insert_hidden(s, text, meta, scope), False, hidden=True)

    q_vec, neighbour = await find_neighbour(text, MEMORY_SOURCES, scope)
    if neighbour is not None and not await is_same(text, neighbour, scope):
        neighbour = None
    async with get_session() as s:
        await lock_scope(s, scope)
        repeat = await _repeat(s, text, scope, on_written, trusted=True)
        if repeat is not None:
            return repeat
        superseded_by = None
        if neighbour is not None and await _unchanged(s, neighbour):
            updated = await _update(s, neighbour, text, meta, q_vec, on_written)
            if updated is not None:
                return updated
            superseded_by = neighbour
        return await _insert(s, text, kind, meta, scope, q_vec, on_written,
                             superseded_by=superseded_by)


async def _repeat(s: AsyncSession, text: str, scope: str, on_written: WrittenHook | None, *,
                  trusted: bool) -> RememberOutcome | None:
    exact = await find_exact(s, text, MEMORY_SOURCES, scope, trusted=trusted)
    if exact is None:
        return None
    event_id, status = exact
    if trusted and status == HIDDEN_STATUS:
        return await _revive(s, event_id, text, on_written)
    log.info("remember: exact dedup hit, event=%s", event_id)
    return RememberOutcome(event_id, True, "exact")


async def _revive(s: AsyncSession, event_id: int, text: str,
                  on_written: WrittenHook | None) -> RememberOutcome | None:
    """Повторный remember текста, который скрыли (в т.ч. откатом remember):
    без этого он молча ничего не делал бы. Возврат из скрытия — тоже в журнал.
    None — пока ждали строку, её текст поправили: это уже не повтор."""
    row = await event_edit.load_row(s, event_id)
    if row.content_text != text:
        return None
    if row.triage_status != HIDDEN_STATUS:
        return RememberOutcome(event_id, True, "exact")
    before, after = await event_edit.set_hidden(s, event_id, hidden=False)
    outcome = RememberOutcome(event_id, True, "exact", unhidden=True, before=before, after=after)
    if on_written is not None:
        await on_written(s, outcome)
    log.info("remember: hidden event=%s unhidden by repeated remember", event_id)
    return outcome


async def _unchanged(s: AsyncSession, neighbour: Neighbour) -> bool:
    """Пока считали эмбеддинг и думала модель, кандидата могли поправить или скрыть.
    Строка остаётся заблокированной до конца транзакции."""
    try:
        row = await event_edit.load_row(s, neighbour.event_id)
    except event_edit.EventNotFound:
        return False
    return row.content_text == neighbour.text and row.triage_status not in SKIPPED_STATUSES


async def _update(s: AsyncSession, neighbour: Neighbour, text: str, meta: dict[str, Any],
                  q_vec: list[float] | None,
                  on_written: WrittenHook | None) -> RememberOutcome | None:
    """Похожая запись получает новый текст; прежний остаётся в снимке `before`.
    None — запись сейчас занята воркером, тогда пишем новую рядом."""
    event_id = neighbour.event_id
    try:
        before, after = await event_edit.update_event(
            s, event_id, content_text=text, metadata_patch=meta)
    except event_edit.EventBusy:
        log.info("remember: similar event=%s is busy — writing alongside", event_id)
        return None
    if q_vec is not None:
        await _write_vector(s, event_id, q_vec)
    outcome = RememberOutcome(event_id, True, "updated", event_id, neighbour.similarity,
                              before=before, after=after)
    if on_written is not None:
        await on_written(s, outcome)
    log.info("remember: event=%s updated (similarity %.3f)", event_id, neighbour.similarity)
    return outcome


async def _insert(s: AsyncSession, text: str, kind: str, meta: dict[str, Any], scope: str,
                  q_vec: list[float] | None, on_written: WrittenHook | None, *,
                  superseded_by: Neighbour | None = None) -> RememberOutcome:
    values: dict[str, Any] = {
        "source": CLAUDE_SOURCE, "account": scope, "category": kind,
        "content_text": text, "metadata_": meta,
        "occurred_at": utc_naive_now(), "triage_status": "pending",
    }
    if superseded_by is not None:
        values["triage_status"] = SUPERSEDED_STATUS
        values["triage_metadata"] = {"superseded_by": superseded_by.event_id,
                                     "similarity": superseded_by.similarity}
    event_id = await insert_fact_row(s, values, key=scope_key(scope, text))
    if superseded_by is not None:
        outcome = RememberOutcome(event_id, True, "semantic", superseded_by.event_id,
                                  superseded_by.similarity)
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
