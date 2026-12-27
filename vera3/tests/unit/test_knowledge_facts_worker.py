"""Разбор фактов: что происходит со строкой очереди при каждом исходе. База и модель поддельные."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from vera_shared.knowledge import facts_worker as worker
from vera_shared.knowledge import model_facts
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.facts import FACT_KINDS
from vera_shared.knowledge.processing import CHANGED_RETRY, Claimed
from vera_shared.knowledge.queue import Change, Mutation
from vera_shared.llm import broker_client, broker_conn, broker_job_calls
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, LLMJobPending
from vera_shared.llm.queue_route import KNOWLEDGE_FACTS_QUEUE
from vera_shared.llm.templates_core import TEMPLATES

VIEW = EventView(row_id=1, source="vera_chat", account="me", event_id="tg:1:1", status="done",
                 occurred_at=datetime(2026, 12, 24), text="Решили ехать")


@pytest.fixture
def desk(monkeypatch):
    """Одна строка для модели; журнал вызовов очереди."""
    monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
    monkeypatch.setenv("KNOWLEDGE_FACTS", "model")
    monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2026-12-24")
    log: list[tuple] = []
    state = {"found": (VIEW, EventContext("veranda", 5), {}), "change": Change.NEW, "usable": True}

    async def claim(limit, scope):
        return [Claimed(Mutation(VIEW.ref, state["change"], 1), 0, 1, "lease")] if scope.needs_model else []

    async def read(*_):
        return state["found"]

    async def finish(_, facts=()):
        log.append(("finish", len(list(facts))))
        return True

    async def postpone(_, outcome, delay):
        log.append(("postpone", outcome, delay))

    async def fail(_, reason):
        log.append(("fail", reason))

    async def stale(*_):
        return 0

    for name, fake in (("claim_items", claim), ("drop_stale_facts", stale), ("_read", read), ("finish_item", finish),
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
async def test_the_real_broker_client_sends_the_call_to_its_own_queue(monkeypatch, sqlite_db):
    """Подменена только сеть: агент, инструкция и очередь проходят через настоящий клиент."""
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setenv("AGENT_QUEUES", KNOWLEDGE_FACTS_QUEUE)
    for part, name, value in ((broker_conn, "BROKER_URL", "https://broker.test"), (broker_conn, "BROKER_PROJECT_KEY", "x"),
                              (broker_conn, "_http", None), (broker_job_calls, "_post", post),
                              (broker_client, "_poll_job", AsyncMock(return_value=('{"facts": []}', {})))):
        monkeypatch.setattr(part, name, value)
    assert await model_facts.ask_broker("Оплатили 500 USD", 1, "key:0") == '{"facts": []}'
    [sent] = post.await_args_list
    _, _, params, payload = sent.args
    assert params == {"queue": KNOWLEDGE_FACTS_QUEUE}, "запасного маршрута нет"
    assert sent.kwargs["idempotency_key"] == "knowledge-facts:key:0"
    assert payload["labels"]["agent"] == "knowledge-facts" and "500 USD" in payload["messages"][-1]["content"]


def test_the_instruction_names_every_kind_and_attribute():
    prompt = TEMPLATES[model_facts.AGENT]
    assert all(word in prompt for word in (*FACT_KINDS, *model_facts.ATTRIBUTES))


@pytest.mark.asyncio
async def test_a_retry_after_a_failure_asks_anew_and_a_pending_job_is_kept(desk, monkeypatch):
    keys: list[str] = []

    async def ask(_, __, key):
        keys.append(key)
        return '{"facts": []}'

    for attempts in (0, 0, 1):
        item = Claimed(Mutation(VIEW.ref, Change.NEW, 1), attempts, 1, "lease")
        await worker._attempt(item, ask)
    assert keys[0] == keys[1] != keys[2]
