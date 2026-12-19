"""Очереди Брокера у агентов: queue= с откатом на capability на каждом вызове."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import vera_shared.llm.broker_client as bc
from vera_shared.llm import queue_route as qr
from vera_shared.llm.broker_errors import BrokerCallFailed


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("AGENT_QUEUES", raising=False)
    qr.reset_absent()
    yield
    qr.reset_absent()


@pytest.mark.asyncio
async def test_queue_used_when_broker_has_it(monkeypatch):
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(bc, "_post", post)
    await bc._submit_job(object(), "chat:fast", "agent.triage", {"messages": []})
    assert post.await_args.args[2] == {"queue": "agent.triage"}
    assert post.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 503])
async def test_missing_queue_falls_back_to_capability_once_then_remembered(monkeypatch, status):
    post = AsyncMock(side_effect=[BrokerCallFailed("no", status), {"job_id": 2},
                                  {"job_id": 3}])
    monkeypatch.setattr(bc, "_post", post)
    assert (await bc._submit_job(object(), "vision", "agent.media-vision", {}))["job_id"] == 2
    assert [c.args[2] for c in post.await_args_list] == [
        {"queue": "agent.media-vision"}, {"capability": "vision"}]
    await bc._submit_job(object(), "vision", "agent.media-vision", {})
    assert post.await_args_list[-1].args[2] == {"capability": "vision"}  # без повторной пробы


@pytest.mark.asyncio
async def test_other_errors_do_not_resubmit(monkeypatch):
    post = AsyncMock(side_effect=BrokerCallFailed("boom", 500))
    monkeypatch.setattr(bc, "_post", post)
    with pytest.raises(BrokerCallFailed):
        await bc._submit_job(object(), "chat:fast", "agent.triage", {})
    assert post.await_count == 1


@pytest.mark.asyncio
async def test_kill_switch_and_no_queue_use_capability(monkeypatch):
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(bc, "_post", post)
    await bc._submit_job(object(), "structured", None, {})
    monkeypatch.setenv("AGENT_QUEUES", "off")
    await bc._submit_job(object(), "structured", "agent.session-parser", {})
    assert [c.args[2] for c in post.await_args_list] == [{"capability": "structured"}] * 2


def test_no_secrets_in_queue_names():
    for name in (qr.TRIAGE_QUEUE, qr.MEDIA_VISION_QUEUE, qr.SESSION_PARSER_QUEUE,
                 qr.SESSION_MERGE_QUEUE):
        assert name.replace(".", "").replace("-", "").isalpha()
