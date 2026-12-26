"""5xx Брокера: простой ничего не стоит событию, а своя вина события ограничена числом попыток."""
from __future__ import annotations

import pytest
from brain_triage import concurrency, server_fault
from brain_triage.concurrency import BATCH_MISS_ERROR, NO_CAPACITY, SERVER_FAULT
from brain_triage.result_write import _returned_values
from vera_shared.db.models import EventRow
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown

ERROR = "broker call failed: broker 500: boom"
FAULT = (1, SERVER_FAULT, None, ERROR)
DONE = (2, "done", {"importance": 1}, None)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(server_fault, "_pass", 0)
    monkeypatch.setattr(server_fault, "_answered", 0)
    monkeypatch.setattr(server_fault, "_unjudged", {})


@pytest.mark.parametrize(("error", "status"), [
    (LLMCallFailed(ERROR), SERVER_FAULT),
    (LLMCallFailed("broker poll 502: bad gateway"), SERVER_FAULT),
    (LLMCallFailed("broker network: refused"), NO_CAPACITY),
    (LLMCallFailed("broker 503: no provider available"), NO_CAPACITY),
    (LLMCallFailed("broker 429: slow down"), NO_CAPACITY),
    (LLMCoolingDown("chat:fast", 30), NO_CAPACITY),
    (LLMCallFailed("model refused"), "pending"),
])
def test_only_an_answer_with_5xx_is_a_server_fault(error, status):
    assert concurrency._returned(error) == status


def test_outage_costs_nothing():
    for _ in range(5):
        assert server_fault.settle([FAULT], set()) == [(1, NO_CAPACITY, None, ERROR)]


def test_event_is_at_fault_when_another_is_answered_in_the_same_pass():
    assert server_fault.settle([FAULT, DONE], set()) == [(1, "pending", None, ERROR), DONE]


def test_event_is_at_fault_when_others_were_answered_after_its_5xx():
    """Событие всегда одно в своём проходе: первый 5xx ничего не стоит, следующий уже попытка."""
    assert server_fault.settle([FAULT], set())[0][1] == NO_CAPACITY
    server_fault.settle([DONE], set())
    assert server_fault.settle([FAULT], set())[0][1] == "pending"
    assert server_fault.settle([FAULT], set())[0][1] == NO_CAPACITY   # с тех пор никто не ответил


def test_start_of_an_outage_costs_nothing():
    """Брокер только что отвечал и упал: ни попыток, ни дробления пачек, сколько бы он ни лежал."""
    server_fault.settle([DONE], set())
    for _ in range(5):
        batch = [(n, SERVER_FAULT, None, ERROR) for n in (3, 4)]
        got = server_fault.settle([FAULT, *batch], {3, 4})
        assert [(status, error) for _, status, _, error in got] == [(NO_CAPACITY, ERROR)] * 3
    recovered = [(n, "done", {"importance": 1}, None) for n in (1, 3, 4)]
    assert server_fault.settle(recovered, {3, 4}) == recovered
    assert server_fault._unjudged == {}


def test_memory_of_unjudged_faults_is_bounded(monkeypatch):
    monkeypatch.setattr(server_fault, "_REMEMBERED", 2)
    server_fault.settle([(n, SERVER_FAULT, None, ERROR) for n in (1, 2, 3)], set())
    assert list(server_fault._unjudged) == [2, 3]


def test_batch_is_split_before_anybody_is_blamed():
    assert server_fault.settle([FAULT, DONE], {1})[0] == (1, "pending", None, BATCH_MISS_ERROR)


def _row(**values) -> EventRow:
    return EventRow(**{"id": 1, "source": "telegram", "triage_retry_count": 0, **values})


def test_only_the_first_batch_miss_is_free():
    assert _returned_values(_row(), "pending", BATCH_MISS_ERROR) == {"triage_status": "pending"}
    failed = _returned_values(_row(triage_retry_count=2, triage_error="bad json"), "pending", BATCH_MISS_ERROR)
    assert failed["triage_retry_count"] == 3 and failed["triage_next_retry_at"]
