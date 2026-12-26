"""H2: кеш результатов Веры в brain-search — /context/event, /context/transaction, вектор запроса."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from brain_search import pipeline
from brain_search.context import cached, event_repo
from brain_search.context import event_context as ec
from brain_search.context.cache import TtlCache
from brain_search.context.models import (
    Candidate,
    EventContextQuery,
    Match,
    TransactionContext,
    TransactionQuery,
)
from sqlalchemy import update
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

pytestmark = pytest.mark.asyncio
T0 = datetime(2026, 12, 1, 12, 0, 0)
WA = {"chat_id": "77@s.whatsapp.net"}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setattr(event_repo, "open_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(ec, "_owner", AsyncMock(return_value=1))
    cached.forget_context_cache()
    pipeline._vectors.clear()
    yield
    cached.forget_context_cache()
    pipeline._vectors.clear()


@pytest.fixture
def unhurried(monkeypatch) -> None:
    """Проверяем сам кеш, а не сроки: занятая машина не должна влиять на итог. Сроки проверяют отдельные тесты."""
    async def run(_self, _part, step, _fallback):
        return await step()
    monkeypatch.setattr(cached.Deadline, "run", run)
    monkeypatch.setattr(cached.Deadline, "remaining_ms", lambda _self: 1500)


@pytest.fixture
def computed(monkeypatch, unhurried) -> list[int]:
    seen: list[int] = []
    real = cached.event_context

    async def spy(q: EventContextQuery):
        seen.append(q.event_id)
        return await real(q)
    monkeypatch.setattr(cached, "event_context", spy)
    return seen


def event(eid: int, minutes: int, **meta: Any) -> EventRow:
    return EventRow(id=eid, source="whatsapp", source_event_id=str(eid), account="a",
                    content_text=f"msg {eid}", occurred_at=T0 + timedelta(minutes=minutes),
                    triage_status="done", metadata_=meta or WA)


async def add(*rows: EventRow) -> None:
    async with get_session() as s:
        s.add_all(rows)
        await s.commit()


def query(eid: int = 3, before: int = 5) -> EventContextQuery:
    return EventContextQuery(event_id=eid, before=before)


async def test_context_cache_is_off_by_default(sqlite_db, computed, monkeypatch):
    monkeypatch.delenv("CONTEXT_CACHE", raising=False)
    await add(event(1, -2), event(2, -1), event(3, 0))
    await cached.cached_event_context(query())
    await cached.cached_event_context(query())
    assert computed == [3, 3]


async def test_repeat_within_ttl_is_served_from_cache(sqlite_db, computed, monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(1, -2), event(2, -1), event(3, 0))
    first = await cached.cached_event_context(query())
    second = await cached.cached_event_context(query())
    assert computed == [3] and second == first
    assert [t.event_id for t in second.thread] == [1, 2, 3]


async def test_new_message_in_chat_changes_the_key(sqlite_db, computed, monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(1, -2), event(3, 0))
    await cached.cached_event_context(query())
    await add(event(4, -1))  # дозагруженное старое сообщение того же чата
    got = await cached.cached_event_context(query())
    assert computed == [3, 3] and [t.event_id for t in got.thread] == [1, 4, 3]
    await add(event(9, 5, chat_id="other@s.whatsapp.net"))
    await cached.cached_event_context(query())
    assert computed == [3, 3], "чужой чат ключ не меняет"


async def test_hidden_event_is_never_served_from_cache(sqlite_db, computed, monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(1, -2), event(2, -1), event(3, 0))
    await cached.cached_event_context(query())
    async with get_session() as s:
        await s.execute(update(EventRow).where(EventRow.id == 1).values(triage_status="hidden"))
        await s.commit()
    got = await cached.cached_event_context(query())
    assert computed == [3, 3] and 1 not in [t.event_id for t in got.thread]


async def test_queries_do_not_share_entries_and_degraded_is_not_kept(sqlite_db, computed, monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(1, -2), event(2, -1), event(3, 0))
    await cached.cached_event_context(query(3, 5))
    await cached.cached_event_context(query(3, 1))
    await cached.cached_event_context(query(2, 5))
    assert computed == [3, 3, 2]
    degraded = ec.EventContext(event_id=3, source="whatsapp", thread=[], author=None,
                               related=[], open_tasks=[], degraded=True)
    monkeypatch.setattr(cached, "event_context", AsyncMock(return_value=degraded))
    await cached.cached_event_context(query(1, 5))
    await cached.cached_event_context(query(1, 5))
    assert cached.event_context.await_count == 2


async def test_missing_event_is_not_cached(sqlite_db, computed, monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    for _ in range(2):
        with pytest.raises(ec.EventNotFound):
            await cached.cached_event_context(query(42))
    assert computed == [42, 42]


async def test_transaction_cache_and_new_event_invalidates(sqlite_db, monkeypatch, unhurried):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(1, 0))
    answer = TransactionContext(degraded=False, candidates=[Candidate(
        event_id=1, at=T0.isoformat(), source="whatsapp", score=0.9, excerpt="1500",
        match=Match(amount="exact", date=1.0, counterparty=False))])
    fake = AsyncMock(return_value=answer)
    monkeypatch.setattr(cached, "transaction_context", fake)
    q = TransactionQuery(amount=Decimal("1500"), currency="USD", at=T0, direction="out")
    assert await cached.cached_transaction_context(q) == answer
    await cached.cached_transaction_context(q.model_copy(update={"budget_ms": 900}))
    assert fake.await_count == 1, "бюджет ответа в ключ не входит"
    await cached.cached_transaction_context(q.model_copy(update={"amount": Decimal("1501")}))
    await add(event(2, 1))
    await cached.cached_transaction_context(q)
    assert fake.await_count == 3


async def test_transaction_cache_is_off_by_default(sqlite_db, monkeypatch):
    monkeypatch.delenv("CONTEXT_CACHE", raising=False)
    fake = AsyncMock(return_value=TransactionContext(candidates=[], degraded=False))
    monkeypatch.setattr(cached, "transaction_context", fake)
    q = TransactionQuery(amount=Decimal("1"), currency="USD", at=T0, direction="in")
    await cached.cached_transaction_context(q)
    await cached.cached_transaction_context(q)
    assert fake.await_count == 2


@pytest.mark.parametrize(("flag", "calls"), [(None, 3), ("on", 2)])
async def test_query_vector_cache(monkeypatch, flag, calls):
    if flag is None:
        monkeypatch.delenv("CONTEXT_CACHE", raising=False)
    else:
        monkeypatch.setenv("CONTEXT_CACHE", flag)
    embed = AsyncMock(side_effect=lambda texts: [[float(len(texts[0]))]])
    monkeypatch.setattr(pipeline, "embed", embed)
    assert await pipeline.embed_query("сколько на bybit") == [16.0]
    await pipeline.embed_query("сколько на bybit")
    assert await pipeline.embed_query("кто должен") == [10.0]
    assert embed.await_count == calls


def test_ttl_cache_expires_and_evicts():
    now = [0.0]
    cache: TtlCache[int] = TtlCache(10, 2, clock=lambda: now[0])
    cache.put("a", 1)
    cache.put("b", 2)
    cache.put("c", 3)
    assert cache.get("a") is None and cache.get("b") == 2
    now[0] = 10.0
    assert cache.get("b") is None


def _empty(eid: int) -> ec.EventContext:
    return ec.EventContext(event_id=eid, source="whatsapp", thread=[], author=None,
                           related=[], open_tasks=[], degraded=False)


async def test_compute_gets_only_the_remaining_budget(sqlite_db, monkeypatch):
    import asyncio
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(3, 0))
    seen: list[int] = []
    real_key = cached._event_key

    async def slow_key(q):
        await asyncio.sleep(0.2)
        return await real_key(q)

    async def spy(q):
        seen.append(q.budget_ms)
        return _empty(q.event_id)
    monkeypatch.setattr(cached, "_event_key", slow_key)
    monkeypatch.setattr(cached, "event_context", spy)
    await cached.cached_event_context(EventContextQuery(event_id=3, budget_ms=1500))
    assert len(seen) == 1 and seen[0] <= 1300


async def test_exhausted_budget_returns_degraded_without_new_call(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    clock = [0.0]
    monkeypatch.setattr("brain_search.context.deadline.monotonic", lambda: clock[0])
    computed = AsyncMock(side_effect=lambda q: _empty(q.event_id))
    tx = AsyncMock()

    async def slow_key(_q):
        clock[0] += 0.26  # 260 из 300 мс ушли на ключ: на расчёт меньше MIN_STATEMENT_MS
        return ("k",)
    monkeypatch.setattr(cached, "_event_key", slow_key)
    monkeypatch.setattr(cached, "_tx_key", slow_key)
    monkeypatch.setattr(cached, "event_context", computed)
    monkeypatch.setattr(cached, "transaction_context", tx)
    got = await cached.cached_event_context(EventContextQuery(event_id=3, budget_ms=300))
    assert got.degraded and got.event_id == 3 and got.thread == []
    q = TransactionQuery(amount=Decimal("1"), currency="USD", at=T0, direction="in", budget_ms=300)
    got_tx = await cached.cached_transaction_context(q)
    assert got_tx.degraded and got_tx.candidates == []
    assert computed.await_count == 0 and tx.await_count == 0, "ни одного нового вызова"


async def test_hidden_check_after_hit_is_bounded_by_the_same_deadline(sqlite_db, monkeypatch):
    import asyncio
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    await add(event(3, 0))
    computed = AsyncMock(side_effect=lambda q: _empty(q.event_id))
    monkeypatch.setattr(cached, "event_context", computed)
    monkeypatch.setattr(cached, "_event_key", AsyncMock(return_value=("k",)))  # срок здесь тратит только проверка скрытых
    await cached.cached_event_context(EventContextQuery(event_id=3, budget_ms=300))
    assert computed.await_count == 1

    async def stuck_hidden(_ids):
        await asyncio.sleep(5)
        return False
    monkeypatch.setattr(cached, "_hidden", stuck_hidden)
    started = asyncio.get_running_loop().time()
    got = await cached.cached_event_context(EventContextQuery(event_id=3, budget_ms=300))
    assert asyncio.get_running_loop().time() - started < 0.6, "проверка скрытых не выходит за бюджет"
    assert got.degraded and computed.await_count == 1, "непроверенный кеш не отдаётся, расчёта нет"


async def test_query_vector_cache_is_keyed_by_embedding_model(monkeypatch):
    monkeypatch.setenv("CONTEXT_CACHE", "on")
    model = ["voyage-3"]
    monkeypatch.setattr(pipeline, "last_embed_model", lambda: model[0])
    embed = AsyncMock(side_effect=lambda texts: [[1.0]])
    monkeypatch.setattr(pipeline, "embed", embed)
    await pipeline.embed_query("кто должен")
    await pipeline.embed_query("кто должен")
    model[0] = "voyage-4"
    await pipeline.embed_query("кто должен")
    assert embed.await_count == 2


async def test_embed_remembers_model_of_last_answer(monkeypatch):
    from vera_shared.llm import broker_embed as emb

    async def fake_post(_c, _path, _params, _payload):
        return {"model": "voyage-3", "embeddings": [[0.1]]}

    async def fake_client():
        return None

    async def no_log(*_a):
        return None
    monkeypatch.setattr(emb, "_post", fake_post)
    monkeypatch.setattr(emb, "_client", fake_client)
    monkeypatch.setattr(emb, "_log_usage", no_log)
    assert await emb.embed_via_broker("x") == [[0.1]]
    assert emb.last_embed_model() == "voyage-3"
