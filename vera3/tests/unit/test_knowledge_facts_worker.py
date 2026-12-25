"""Разбор фактов: что происходит со строкой очереди при каждом исходе. База и модель поддельные."""
from __future__ import annotations

from datetime import datetime

import pytest
from vera_shared.knowledge import facts_worker as worker
from vera_shared.knowledge import model_facts
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.processing import CHANGED_RETRY, Claimed
from vera_shared.knowledge.queue import Change, Mutation
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, LLMJobPending

VIEW = EventView(row_id=1, source="vera_chat", account="me", event_id="tg:1:1", status="done",
                 occurred_at=datetime(2026, 12, 24), text="Решили ехать")


@pytest.fixture
def desk(monkeypatch):
    """Одна строка для модели; журнал вызовов очереди."""
    monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
    monkeypatch.setenv("KNOWLEDGE_FACTS", "model")
    monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2026-12-24")
    log: list[tuple] = []
    state = {"found": (VIEW, EventContext("veranda", 5)), "change": Change.NEW, "usable": True}

    async def claim(limit, scope):
        return [Claimed(Mutation(VIEW.ref, state["change"], 1), 0, 1, "lease")] if scope.needs_model else []

    async def read(_):
        return state["found"]

    async def finish(_, facts=()):
        log.append(("finish", len(list(facts))))
        return True

    async def postpone(_, outcome, delay):
        log.append(("postpone", outcome, delay))

    async def fail(_, reason):
        log.append(("fail", reason))

    for name, fake in (("claim_items", claim), ("_read", read), ("finish_item", finish),
                       ("postpone_item", postpone), ("fail_item", fail), ("queue_usable", lambda _: state["usable"])):
        monkeypatch.setattr(worker, name, fake)
    return state, log


def _ask(result):
    async def ask(*_):
        if isinstance(result, BaseException):
            raise result
        return result
    return ask


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "expected"), [
    ('{"facts": []}', ("finish", 0)),
    ("мусор", ("fail", "bad_answer")),
    (LLMCallFailed("x"), ("fail", "model_failed")),
    (LLMCoolingDown("x", 60), ("postpone", "no_model", worker.NO_MODEL_RETRY)),
    (LLMJobPending(1, "x"), ("postpone", "model_pending", worker.PENDING_RETRY)),
    (RuntimeError("Решили ехать"), ("fail", "error"))])
async def test_every_outcome_has_its_own_end(desk, caplog, result, expected):
    _, log = desk
    await worker.run_facts(10, _ask(result))
    assert log == [expected]
    assert "Решили ехать" not in caplog.text


@pytest.mark.asyncio
async def test_a_changed_event_waits_and_is_not_closed_empty(desk):
    state, log = desk
    state["found"] = None
    assert await worker.run_facts(10, _ask(AssertionError())) == {"changed": 1}
    assert log == [("postpone", "revision_changed", CHANGED_RETRY)]


@pytest.mark.asyncio
async def test_a_retraction_never_reads_the_event(desk):
    state, log = desk
    state.update(change=Change.RETRACTED, found=None)
    assert await worker.run_facts(10, _ask(AssertionError())) == {"retracted": 1}
    assert log == [("finish", 0)]


@pytest.mark.asyncio
async def test_no_broker_queue_no_model_rows(desk):
    state, log = desk
    state["usable"] = False
    assert not await worker.run_facts(10, _ask(AssertionError()))
    assert log == []


@pytest.mark.asyncio
async def test_the_broker_call_has_its_own_queue_and_no_paid_fallback(monkeypatch):
    seen = {}

    async def chat(messages, **options):
        seen.update(options)
        return '{"facts": []}', {}

    monkeypatch.setattr(model_facts, "chat_async", chat)
    await model_facts.ask_broker("текст", 1, "key")
    assert seen["queue"] == model_facts.FACTS_QUEUE and seen["require_queue"] is True
    assert seen["idempotency_key"] == "knowledge-facts:key"
