"""Договор с Брокером о цепочке агента: сколько ждёт клиент и что он делает, когда уходит раньше.

Парный тест в AIbroker: tests/test_agent_chains.py,
test_a_client_with_its_own_budget_leaves_and_a_patient_one_gets_the_last_answer.
"""
from __future__ import annotations

import time
from unittest.mock import AsyncMock

import httpx
import pytest
import vera_shared.llm.broker_client as bc
import vera_shared.llm.broker_conn as conn
import vera_shared.llm.broker_job_calls as jc
from server_dispatcher.queue_client import QueueClient, broker_http
from vera_shared.llm.broker_errors import BrokerJobPending

pytestmark = pytest.mark.asyncio
WAIT_S = 300          # 90 + 60 + 30 с, ожидание 30 с и самый долгий шаг
LAST_ANSWER_S = 200   # две первые модели не ответили, отвечает последняя


class Broker:
    """Одно задание: ответ последней модели готов через LAST_ANSWER_S после постановки."""

    def __init__(self, clock) -> None:
        self.clock, self.calls, self.at = clock, [], None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if request.url.path == "/v1/jobs":
            self.at = self.clock()
            return httpx.Response(202, json={"job_id": 17, "status": "pending", "poll_after_s": 10, "wait_s": WAIT_S})
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"status": "cancelled"})
        if self.clock() - self.at < LAST_ANSWER_S:
            return httpx.Response(200, json={"job_id": 17, "status": "pending", "poll_after_s": 10})
        return httpx.Response(200, json={"job_id": 17, "status": "done", "text": "last model"})

    @property
    def writes(self) -> list[str]:
        return [path for method, path in self.calls if method == "POST"]


@pytest.fixture
def broker(monkeypatch):
    slept = []

    async def sleep(seconds, *_):
        slept.append(seconds)

    real = time.monotonic
    monkeypatch.setattr("vera_shared.llm.broker_jobs.time.monotonic", lambda: real() + sum(slept))
    monkeypatch.setattr("vera_shared.llm.broker_jobs.asyncio.sleep", sleep)
    fake = Broker(time.monotonic)
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url="https://example.test")
    monkeypatch.setattr(conn, "BROKER_URL", "https://example.test")
    monkeypatch.setattr(bc, "JOB_POLL_DEADLINE_S", 120.0)
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=http))
    monkeypatch.setattr(bc, "prepare_payload", AsyncMock(return_value={"labels": {"agent": "memory-judge", "prompt_version": "1"}}))
    monkeypatch.setattr(jc, "_log_usage", AsyncMock())
    return fake


async def _ask(**options):
    return await bc.chat_async_via_broker(
        agent="memory-judge", messages=[{"role": "user", "content": "x"}], queue="agent.memory", **options)


async def test_a_client_without_a_budget_gets_the_answer_of_the_last_model(broker):
    text, _ = await _ask()
    assert text == "last model"
    assert broker.writes == ["/v1/jobs"]


async def test_wait_s_does_not_extend_a_client_budget(broker):
    started = time.monotonic()
    with pytest.raises(BrokerJobPending) as left:
        await _ask(poll_deadline_s=30)
    assert time.monotonic() - started < 60
    assert broker.writes == ["/v1/jobs"]
    # он возвращается за тем же заданием, а не ставит второе
    text, _ = await _ask(poll_deadline_s=WAIT_S, resume_job_id=left.value.job_id)
    assert text == "last model" and broker.writes == ["/v1/jobs"]


async def test_the_live_dispatcher_leaves_on_its_own_budget_and_cancels(monkeypatch):
    monkeypatch.setattr("server_dispatcher.queue_client.prepare_payload", AsyncMock(return_value={}))
    fake = Broker(time.monotonic)
    async with broker_http("fixture-key", httpx.MockTransport(fake)) as http:
        started = time.monotonic()
        result = await QueueClient(http, "https://example.test", cancel_pending=True).ask(
            [{"role": "user", "content": "x"}], 1.5, "one")
    assert result.outcome == "timeout" and result.error_kind == "deadline"
    assert time.monotonic() - started < 10
    assert fake.writes == ["/v1/jobs", "/v1/jobs/17/cancel"]
