"""`/context/event` и `/context/transaction` через кеш процесса (H2), если `CONTEXT_CACHE` включён."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from time import monotonic

from vera_shared.db.engine import get_session

from brain_search.context import event_repo as repo
from brain_search.context.cache import CONTEXT_TTL_S, TtlCache, context_cache_on
from brain_search.context.deadline import Deadline
from brain_search.context.event_context import event_context
from brain_search.context.models import (
    EventContext,
    EventContextQuery,
    TransactionContext,
    TransactionQuery,
)
from brain_search.context.tx_context import transaction_context

#: нижняя граница схемы запроса (`budget_ms ge=100`): меньше остаток не бывает
MIN_BUDGET_MS = 100
#: на ключ кеша — не больше четверти бюджета ответа: опоздали — считаем без кеша
_KEY_SHARE = 4
_events: TtlCache[EventContext] = TtlCache(CONTEXT_TTL_S, 512)
_txs: TtlCache[TransactionContext] = TtlCache(CONTEXT_TTL_S, 256)


def forget_context_cache() -> None:
    _events.clear()
    _txs.clear()


async def _event_key(q: EventContextQuery) -> tuple | None:
    async with get_session() as s:
        hit = await repo.load_event(s, q.event_id)
        return None if hit is None else (q.event_id, q.before, await repo.chat_marker(s, hit))


async def _tx_key(q: TransactionQuery) -> tuple:
    async with get_session() as s:
        latest = await repo.latest_event_id(s)
    return (*q.model_dump(exclude={"budget_ms"}, mode="json").items(), ("latest", latest))


async def _hidden(ids: list[int]) -> bool:
    async with get_session() as s:
        return await repo.any_hidden(s, ids)


async def _through(budget_ms: int, key_of: Callable[[], Awaitable[tuple | None]],
                   cache: TtlCache, ids_of: Callable[[object], list[int]],
                   compute: Callable[[int], Awaitable[object]]) -> object:
    """Ключ и проверка скрытых идут из того же бюджета: расчёт получает остаток, а не весь."""
    started = monotonic()
    key = await Deadline(budget_ms // _KEY_SHARE).run("cache_key", key_of, None)
    if key is not None and (got := cache.get(key)) is not None and not await _hidden(ids_of(got)):
        return got
    left = budget_ms - int((monotonic() - started) * 1000)
    fresh = await compute(max(MIN_BUDGET_MS, left))
    if key is not None and not fresh.degraded:
        cache.put(key, fresh)
    return fresh


def _event_ids(ctx: EventContext) -> list[int]:
    return [ctx.event_id, *(t.event_id for t in ctx.thread), *(r.event_id for r in ctx.related)]


async def cached_event_context(q: EventContextQuery) -> EventContext:
    if not context_cache_on():
        return await event_context(q)
    return await _through(q.budget_ms, lambda: _event_key(q), _events, _event_ids,
                          lambda ms: event_context(q.model_copy(update={"budget_ms": ms})))


async def cached_transaction_context(q: TransactionQuery) -> TransactionContext:
    if not context_cache_on():
        return await transaction_context(q)
    return await _through(q.budget_ms, lambda: _tx_key(q), _txs,
                          lambda ctx: [c.event_id for c in ctx.candidates],
                          lambda ms: transaction_context(q.model_copy(update={"budget_ms": ms})))
