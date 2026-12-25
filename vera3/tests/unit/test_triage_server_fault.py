"""5xx Брокера: простой ничего не стоит событию, а своя вина события ограничена числом попыток."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from brain_triage import concurrency, retry_loop, server_fault
from brain_triage.concurrency import BATCH_MISS_ERROR, NO_CAPACITY, SERVER_FAULT
from brain_triage.worker import _returned_values
from vera_shared.db.models import EventRow
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown

ERROR = "broker call failed: broker 500: boom"
FAULT = (1, SERVER_FAULT, None, ERROR)
DONE = (2, "done", {"importance": 1}, None)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [10_000.0]
    monkeypatch.setattr(server_fault, "monotonic", lambda: now[0])
    monkeypatch.setattr(server_fault, "_answered_at", float("-inf"))
    return now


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
    assert server_fault.settle([FAULT], set()) == [(1, NO_CAPACITY, None, ERROR)]


def test_event_is_at_fault_while_others_get_answers(clock):
    assert server_fault.settle([FAULT, DONE], set()) == [(1, "pending", None, ERROR), DONE]
    clock[0] += 29 * 60
    assert server_fault.settle([FAULT], set())[0][1] == "pending"
    clock[0] += 2 * 60
    assert server_fault.settle([FAULT], set())[0][1] == NO_CAPACITY


def test_batch_is_split_before_anybody_is_blamed():
    assert server_fault.settle([FAULT, DONE], {1})[0] == (1, "pending", None, BATCH_MISS_ERROR)


def _row(**values) -> EventRow:
    return EventRow(**{"id": 1, "source": "telegram", "triage_retry_count": 0, **values})


def test_only_the_first_batch_miss_is_free():
    assert _returned_values(_row(), "pending", BATCH_MISS_ERROR) == {"triage_status": "pending"}
    failed = _returned_values(_row(triage_retry_count=2, triage_error="bad json"), "pending", BATCH_MISS_ERROR)
    assert failed["triage_retry_count"] == 3 and failed["triage_next_retry_at"]


@pytest.mark.asyncio
async def test_empty_events_are_never_looked_for_in_the_whole_table(monkeypatch):
    ages = []

    async def close(age):
        ages.append(age)
        if len(ages) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(retry_loop.asyncio, "sleep", AsyncMock())
    for name in ("retry_errors", "release_dead"):
        monkeypatch.setattr(retry_loop, name, AsyncMock())
    monkeypatch.setattr(retry_loop, "close_empty", close)
    with pytest.raises(asyncio.CancelledError):
        await retry_loop._retry_failed_loop()
    assert ages[0] <= timedelta(days=14) and ages[1] == timedelta(days=1)
