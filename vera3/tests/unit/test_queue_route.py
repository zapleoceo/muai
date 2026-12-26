"""Очереди Брокера у агентов (office B3): opt-in, откат только по прямому отказу Брокера."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import httpx
import pytest
import vera_shared.llm.broker_client as bc
import vera_shared.llm.broker_job_calls as jc
import vera_shared.llm.broker_post as bpost
from vera_shared.llm import queue_route as qr
from vera_shared.llm.broker_errors import BrokerCallFailed, BrokerJobPending

UNKNOWN = BrokerCallFailed("broker 404: {\"detail\":\"unknown route queue 'agent.triage'\"}", 404)
OFF = BrokerCallFailed("broker 503: {\"detail\":\"route queues are switched off\"}", 503)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("AGENT_QUEUES", "on")
    qr.reset_absent()
    yield
    qr.reset_absent()


def _paths(post):
    return [c.args[2] for c in post.await_args_list]


def test_unset_or_other_value_means_off(monkeypatch):
    monkeypatch.delenv("AGENT_QUEUES", raising=False)
    assert not qr.queue_enabled(qr.TRIAGE_QUEUE)
    for value in ("", "1", "off"):
        monkeypatch.setenv("AGENT_QUEUES", value)
        assert not qr.queue_enabled(qr.TRIAGE_QUEUE)
    monkeypatch.setenv("AGENT_QUEUES", "on")
    assert qr.queue_enabled(qr.TRIAGE_QUEUE)


@pytest.mark.asyncio
async def test_a_named_queue_does_not_switch_the_others(monkeypatch):
    monkeypatch.setenv("AGENT_QUEUES", "agent.memory, agent.other")
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(jc, "_post", post)
    for queue in ("agent.memory", qr.SESSION_PARSER_QUEUE, "chat-smart"):
        await jc._submit_job(object(), "chat:smart", queue, {})
    assert _paths(post) == [{"queue": "agent.memory"}, {"capability": "chat:smart"}, {"capability": "chat:smart"}]


@pytest.mark.asyncio
async def test_unset_uses_capability_only(monkeypatch):
    monkeypatch.delenv("AGENT_QUEUES", raising=False)
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(jc, "_post", post)
    await jc._submit_job(object(), "vision", "agent.media-vision", {})
    assert _paths(post) == [{"capability": "vision"}]


@pytest.mark.asyncio
async def test_queue_used_when_broker_has_it(monkeypatch):
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(jc, "_post", post)
    await jc._submit_job(object(), "chat:fast", "agent.triage", {"messages": []})
    assert _paths(post) == [{"queue": "agent.triage"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("err", [UNKNOWN, OFF])
async def test_direct_absence_falls_back_once_and_is_remembered(monkeypatch, err):
    post = AsyncMock(side_effect=[err, {"job_id": 2}, {"job_id": 3}])
    monkeypatch.setattr(jc, "_post", post)
    assert (await jc._submit_job(object(), "vision", "agent.media-vision", {}))["job_id"] == 2
    await jc._submit_job(object(), "vision", "agent.media-vision", {})
    assert _paths(post) == [{"queue": "agent.media-vision"}, {"capability": "vision"},
                            {"capability": "vision"}]


@pytest.mark.asyncio
async def test_absent_timer_expiry_probes_queue_again(monkeypatch):
    post = AsyncMock(side_effect=[UNKNOWN, {"job_id": 2}, {"job_id": 3}])
    monkeypatch.setattr(jc, "_post", post)
    await jc._submit_job(object(), "vision", "agent.media-vision", {})
    qr._absent_until["agent.media-vision"] = 0.0  # минута прошла
    await jc._submit_job(object(), "vision", "agent.media-vision", {})
    assert _paths(post)[-1] == {"queue": "agent.media-vision"}


@pytest.mark.asyncio
@pytest.mark.parametrize("err", [
    BrokerCallFailed("broker 400: bad request", 400),
    BrokerCallFailed("broker 403: agent_policy_violation", 403),
    BrokerCallFailed("broker 403: project lacks scope llm:vision", 403),
    BrokerCallFailed("broker 429: request_cap_exhausted", 429),
    BrokerCallFailed("broker 500: boom", 500),
    BrokerCallFailed("broker 503: upstream unavailable (proxy)", 503),
    BrokerCallFailed("broker 404: not found", 404),
    BrokerCallFailed("broker network: ReadTimeout"),
])
async def test_other_failures_never_resubmit_on_capability(monkeypatch, err):
    post = AsyncMock(side_effect=err)
    monkeypatch.setattr(jc, "_post", post)
    with pytest.raises(BrokerCallFailed):
        await jc._submit_job(object(), "vision", "agent.media-vision", {})
    assert post.await_count == 1
    assert "agent.media-vision" not in qr._absent_until


@pytest.mark.asyncio
async def test_post_network_error_keeps_no_status(monkeypatch):
    class Boom:
        async def post(self, *a, **k):
            raise httpx.ReadTimeout("t")

    with pytest.raises(BrokerCallFailed) as e:
        await bpost._post(Boom(), "/v1/jobs", {"queue": "q"},
                       {"labels": {"agent": "studio", "prompt_version": "0"}})
    assert e.value.status is None


@pytest.mark.asyncio
async def test_accepted_queue_then_poll_ceiling_is_one_post(monkeypatch, sqlite_db):
    post = AsyncMock(return_value={"job_id": 7, "poll_after_s": 1})
    monkeypatch.setattr(jc, "_post", post)
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(jc, "poll_job", AsyncMock(side_effect=BrokerJobPending(7, 5)))
    with pytest.raises(BrokerJobPending):
        await bc.chat_async_via_broker(agent="studio", messages=[{"role": "user", "content": "test"}], capability="vision",
                                       queue="agent.media-vision")
    assert _paths(post) == [{"queue": "agent.media-vision"}]


@pytest.mark.asyncio
async def test_pinned_model_skips_the_queue(monkeypatch, sqlite_db):
    post = AsyncMock(return_value={"job_id": 7, "poll_after_s": 1})
    monkeypatch.setattr(jc, "_post", post)
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(jc, "poll_job", AsyncMock(return_value={"text": "ok"}))
    monkeypatch.setattr(jc, "_log_usage", AsyncMock())
    await bc.chat_async_via_broker(agent="studio", messages=[{"role": "user", "content": "test"}], capability="vision", model="m",
                                   queue="agent.media-vision")
    assert _paths(post) == [{"capability": "vision"}]


@pytest.mark.asyncio
async def test_fallback_log_has_no_response_body(monkeypatch, caplog):
    secret = BrokerCallFailed("broker 404: unknown route queue SECRET-BODY-TEXT", 404)
    monkeypatch.setattr(jc, "_post", AsyncMock(side_effect=[secret, {"job_id": 1}]))
    with caplog.at_level(logging.INFO, logger=jc.log.name):
        await jc._submit_job(object(), "vision", "agent.media-vision", {})
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "agent.media-vision" in logged and "SECRET-BODY-TEXT" not in logged


def test_system_queue_follows_capability():
    assert qr.system_queue_for("chat:smart") == "chat-smart"
    assert qr.system_queue_for("structured") is None


def _err(kind, stage="before_job"):
    return {"type": kind, "stage": stage}


@pytest.mark.parametrize("status,message,refusal,absent", [
    (404, "broker 404: x", _err("queue_absent"), True),
    (503, "broker 503: x", _err("queues_off"), True),
    (503, "x", _err("queue_absent"), False),             # перекрёстные пары
    (404, "x", _err("queues_off"), False),
    (400, "x", _err("queue_absent"), False),
    (404, "x", _err("queue_absent", "mid_job"), False),  # другая стадия
    (404, "x", {"type": "queue_absent"}, False),         # стадии нет
    (404, "x", _err("queue_absent", None), False),
    (404, "broker 404: unknown route queue 'q'", _err("other"), False),  # текст не спасает
    (404, "broker 404: unknown route queue 'q'", {}, False),
    (404, "broker 404: unknown route queue 'q'", None, True),            # старый Брокер
    (503, "broker 503: route queues are switched off", None, True),
    (404, "broker 404: route queues are switched off", None, False),     # чужая пара
    (503, "broker 503: proxy down", None, False),
    (500, "broker 500: unknown route queue", None, False),
])
def test_structured_refusal_decides_text_is_the_old_broker_fallback(status, message, refusal,
                                                                    absent):
    assert qr.is_queue_absent(status, message, refusal) is absent


def _resp(status, payload):
    return httpx.Response(status, json=payload, request=httpx.Request("POST", "http://b/v1/jobs"))


@pytest.mark.asyncio
async def test_post_reads_error_type_from_the_body():
    class C:
        def __init__(self, r):
            self.r = r

        async def post(self, *a, **k):
            return self.r

    body = {"detail": "unknown route queue 'q'", "error": {"type": "queue_absent",
                                                           "stage": "before_job"}}
    with pytest.raises(BrokerCallFailed) as e:
        await bpost._post(C(_resp(404, body)), "/v1/jobs", {"queue": "q"},
                       {"labels": {"agent": "studio", "prompt_version": "0"}})
    assert (e.value.status, e.value.refusal) == (404, body["error"])
    for other in ({"error": "request_cap_exhausted"}, {"detail": "x"}, ["not", "a", "dict"]):
        with pytest.raises(BrokerCallFailed) as e:
            await bpost._post(C(_resp(429, other)), "/v1/jobs", {},
                           {"labels": {"agent": "studio", "prompt_version": "0"}})
        assert e.value.refusal is None


@pytest.mark.asyncio
async def test_structured_queue_absent_falls_back_without_the_old_text(monkeypatch):
    err = BrokerCallFailed("broker 404: gone", 404, _err("queue_absent"))
    post = AsyncMock(side_effect=[err, {"job_id": 2}])
    monkeypatch.setattr(jc, "_post", post)
    await jc._submit_job(object(), "vision", "agent.media-vision", {})
    assert _paths(post)[-1] == {"capability": "vision"}


@pytest.mark.asyncio
@pytest.mark.parametrize("err", [
    BrokerCallFailed("broker 404: unknown route queue 'q'", 404, _err("queue_absent", "mid_job")),
    BrokerCallFailed("broker 404: unknown route queue 'q'", 404, {"type": "queue_absent"}),
    BrokerCallFailed("broker 503: x", 503, _err("queue_absent")),
    BrokerCallFailed("broker 404: unknown route queue 'q'", 404, _err("something")),
])
async def test_other_structured_answers_make_no_second_post(monkeypatch, err):
    post = AsyncMock(side_effect=err)
    monkeypatch.setattr(jc, "_post", post)
    with pytest.raises(BrokerCallFailed):
        await jc._submit_job(object(), "vision", "agent.media-vision", {})
    assert post.await_count == 1
