"""vera_shared.llm.broker_client — toggling, response unpacking, fallback."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest
import vera_shared.llm.broker_client as bc
from vera_shared.llm import agent_registry, outage
from vera_shared.llm.broker_jobs import LONG_POLL_S


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    entry = agent_registry._runtime(agent_registry._entry("studio", None), agent_registry._role("analyst", None))
    monkeypatch.setattr(agent_registry, "get_agent", AsyncMock(return_value=entry))


def test_chat_meta_null_cost_from_subscription_route_is_zero():
    assert bc._chat_meta({"provider": "sub", "cost_usd": None})["cost_usd"] == 0.0


# ─── _log_usage — null-coalescing (found under concurrent-load testing) ────


@pytest.mark.asyncio
async def test_log_usage_coalesces_present_but_null_provider_and_model():
    """Broker responses under load can have provider/model KEY PRESENT with
    an explicit null (job raced/errored mid-write) — dict.get(key, default)
    only falls back when the key is ABSENT, so it let None straight through
    into usage_log's NOT NULL provider/model columns, crashing the insert."""
    captured = {}

    class _FakeSession:
        def add(self, row):
            captured["row"] = row

    class _FakeCtx:
        async def __aenter__(self):
            return _FakeSession()

        async def __aexit__(self, *exc):
            return False

    with patch.object(bc, "get_session", lambda: _FakeCtx()):
        await bc._log_usage(
            {"provider": None, "model": None, "tokens_in": 5, "tokens_out": 1,
             "cost_usd": 0.0, "latency_ms": 10, "request_id": None, "key_label": None},
            workflow="test", event_id=None, capability="chat:fast",
        )

    row = captured["row"]
    assert row.provider == "broker"
    assert row.model == ""


def test_broker_enabled_requires_both_vars(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "")
    assert not bc.broker_enabled()

    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "")
    assert not bc.broker_enabled()

    monkeypatch.setattr(bc, "BROKER_URL", "")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    assert not bc.broker_enabled()

    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    assert bc.broker_enabled()


@pytest.mark.asyncio
async def test_chat_via_broker_unpacks_response(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    fake = AsyncMock()
    fake.status_code = 200
    fake.json = lambda: {
        "text": "hello dima",
        "provider": "cerebras",
        "model": "cerebras/gpt-oss-120b",
        "tokens_in": 12,
        "tokens_out": 3,
        "cost_usd": 0.0,
        "latency_ms": 451,
    }

    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(bc, "poll_job", AsyncMock(return_value=fake.json())), \
         patch.object(bc, "_log_usage", AsyncMock()):
        text, meta = await bc.chat_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}],
            capability="chat:fast",
        )
    assert text == "hello dima"
    assert meta["provider"] == "cerebras"
    assert meta["tokens_in"] == 12
    assert meta["latency_ms"] == 451


@pytest.mark.asyncio
async def test_chat_via_broker_raises_on_5xx(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    fake = AsyncMock()
    fake.status_code = 503
    fake.text = "all providers exhausted"
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=fake)), \
         pytest.raises(bc.BrokerCallFailed, match="503"):
        await bc.chat_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}],
            capability="chat:fast",
        )


@pytest.mark.asyncio
async def test_embed_via_broker_with_str_input(monkeypatch, sqlite_db):
    """str input wraps to [input] — verify it doesn't iterate over chars."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    captured = {}

    async def fake_post(self, url, params=None, json=None, headers=None, timeout=None):
        assert headers == {"X-Agent-Id": "embedding", "X-Prompt-Version": "1"}
        captured["url"] = url
        captured["json"] = json
        r = AsyncMock()
        r.status_code = 200
        r.json = lambda: {
            "embeddings": [[0.1, 0.2, 0.3]],
            "provider": "voyage",
            "model": "voyage/voyage-3",
            "tokens_in": 1,
            "cost_usd": 0.0,
            "latency_ms": 99,
        }
        return r

    with patch.object(httpx.AsyncClient, "post", fake_post), \
         patch.object(bc, "_log_usage", AsyncMock()):
        await agent_registry.save_prompt("embedding", "Index this material", 0)
        vectors = await bc.embed_via_broker("hello")

    assert vectors == [[0.1, 0.2, 0.3]]
    assert captured["json"]["metadata"] == {
        "agent": "embedding", "prompt_version": "1", "context": "Поисковый индекс Веры",
        "task": agent_registry.ROLES["investigator"][1] + "\n\nIndex this material",
    }
    assert captured["json"]["input"] == ["hello"]  # NOT ['h', 'e', 'l', ...]


# ─── chat_async_via_broker (submit+poll /v1/jobs) ──────────────────────────


def _fake_submit(job_id=1, poll_after_s=2):
    r = AsyncMock()
    r.status_code = 202
    r.json = lambda: {"job_id": job_id, "status": "pending",
                       "poll_url": f"/v1/jobs/{job_id}", "poll_after_s": poll_after_s}
    return r


def _fake_poll(status, **extra):
    r = AsyncMock()
    r.status_code = 200
    body = {"job_id": 1, "status": status, **extra}
    r.json = lambda: body
    return r


@pytest.mark.asyncio
async def test_chat_async_via_broker_polls_until_done(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    poll_responses = [
        _fake_poll("pending", poll_after_s=2),
        _fake_poll("done", text="hello dima", provider="cerebras",
                   model="cerebras/gpt-oss-120b", tokens_in=12, tokens_out=3,
                   cost_usd=0.0, latency_ms=451, request_id=999, key_label="k1"),
    ]

    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get", AsyncMock(side_effect=poll_responses)), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         patch.object(bc, "_log_usage", AsyncMock()) as log_mock:
        text, meta = await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="chat:fast",
        )

    assert text == "hello dima"
    assert meta["provider"] == "cerebras"
    assert meta["tokens_in"] == 12
    log_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_chat_async_via_broker_raises_on_job_error(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get",
                       AsyncMock(return_value=_fake_poll("error", error="all providers failed"))), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         pytest.raises(bc.BrokerCallFailed, match="all providers failed"):
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="chat:fast",
        )


@pytest.mark.asyncio
async def test_chat_async_via_broker_raises_on_submit_5xx(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    fake = AsyncMock()
    fake.status_code = 503
    fake.text = "capability not available as async job"
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=fake)), \
         pytest.raises(bc.BrokerCallFailed, match="503"):
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="chat:fast",
        )


@pytest.mark.asyncio
async def test_chat_async_via_broker_raises_after_deadline(monkeypatch):
    """Job stays 'pending' forever — must give up after JOB_POLL_DEADLINE_S,
    not poll the broker indefinitely."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    monkeypatch.setattr(bc, "JOB_POLL_DEADLINE_S", 10.0)

    # monotonic(): once to set the deadline (t=0), then always past it (t=100).
    times = iter([0.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr(bc.time, "monotonic", lambda: next(times, 100.0))

    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get",
                       AsyncMock(return_value=_fake_poll("pending", poll_after_s=2))), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         pytest.raises(bc.BrokerCallFailed, match="still pending"):
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="chat:fast",
        )


# ─── возобновление джобы (resume_job_id) ───────────────────────────────────
# 12.09.2026: три vision-джобы простояли у брокера по 25 минут в очереди, Вера
# сдалась по своему дедлайну и на следующей попытке отправила фото ЗАНОВО —
# модель посчитала каждое дважды. Теперь клиент отдаёт job_id в исключении, а
# следующая попытка возвращается за результатом.


@pytest.mark.asyncio
async def test_deadline_raises_pending_with_job_id(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    times = iter([0.0, 100.0, 100.0])
    monkeypatch.setattr(bc.time, "monotonic", lambda: next(times, 100.0))

    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get",
                       AsyncMock(return_value=_fake_poll("pending", poll_after_s=2))), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         pytest.raises(bc.BrokerJobPending) as exc:
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision",
            poll_deadline_s=10.0,
        )
    assert exc.value.job_id == 1
    assert isinstance(exc.value, bc.BrokerCallFailed)      # старые except-ветки ловят
    assert "still pending after 10s" in str(exc.value)


@pytest.mark.asyncio
async def test_resume_polls_existing_job_without_resubmitting(monkeypatch):
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    done = _fake_poll("done", text="кот", provider="local", model="qwen3vl",
                      tokens_in=1, tokens_out=1, cost_usd=0.0, latency_ms=5)
    with patch.object(httpx.AsyncClient, "post", AsyncMock()) as post, \
         patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=done)) as get, \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         patch.object(bc, "_log_usage", AsyncMock()):
        text, _meta = await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision",
            resume_job_id=482778,
        )
    assert text == "кот"
    post.assert_not_awaited()                              # payload не ушёл второй раз
    assert get.await_args.args[0].endswith("/v1/jobs/482778")


@pytest.mark.asyncio
async def test_resume_of_purged_job_falls_back_to_a_fresh_submit(monkeypatch):
    """Ретенция брокера — 7 дней; 404 на старую джобу = честная переотправка."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    gone = AsyncMock()
    gone.status_code = 404
    gone.text = "job not found"
    done = _fake_poll("done", text="ok", provider="p", model="m",
                      tokens_in=1, tokens_out=1, cost_usd=0.0, latency_ms=5)
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())) as post, \
         patch.object(httpx.AsyncClient, "get", AsyncMock(side_effect=[gone, done])), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         patch.object(bc, "_log_usage", AsyncMock()):
        text, _meta = await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision",
            resume_job_id=999,
        )
    assert text == "ok"
    post.assert_awaited_once()


@pytest.mark.asyncio
async def test_resume_of_errored_job_resubmits_instead_of_replaying_the_failure(monkeypatch):
    """13.09.2026: джоба 484699 упала у брокера «no provider», её id остался у
    фото, и каждая повторная попытка «возобновляла» мёртвую джобу — мгновенный
    error, circuit vision открыт на 30 минут для всех. Упавшую джобу не
    возобновляем: отправляем заново, вердикт выносит свежая."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)

    dead = _fake_poll("error", error="no provider available for vision (gave up after 8 retries)")
    done = _fake_poll("done", text="кот", provider="local", model="m",
                      tokens_in=1, tokens_out=1, cost_usd=0.0, latency_ms=5)
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())) as post, \
         patch.object(httpx.AsyncClient, "get", AsyncMock(side_effect=[dead, done])), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         patch.object(bc, "_log_usage", AsyncMock()):
        text, _meta = await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision",
            resume_job_id=484699,
        )
    assert text == "кот"
    post.assert_awaited_once()


@pytest.mark.asyncio
async def test_fresh_job_error_is_still_a_broker_call_failure(monkeypatch):
    """Без возобновления error — обычный провал: старые except-ветки и
    circuit breaker видят его как раньше."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get",
                       AsyncMock(return_value=_fake_poll("error", error="no provider"))), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         pytest.raises(bc.BrokerCallFailed, match="job 1 failed: no provider") as exc:
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision")
    assert isinstance(exc.value, bc.BrokerJobErrored)


# ─── сбой ОПРОСА — не сбой джобы ───────────────────────────────────────────


def _fake_status(code, text="<html>\n<!--[if lt IE 7]> cloudflare\n</html>"):
    r = AsyncMock()
    r.status_code = code
    r.text = text
    return r


@pytest.mark.asyncio
async def test_poll_502_keeps_polling_until_the_job_is_done(monkeypatch):
    """13.09.2026: один 502 от Cloudflare на GET бросал ожидание, id джобы
    терялся, и фото уходило к модели второй раз."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    done = _fake_poll("done", text="кот", provider="local", model="m",
                      tokens_in=1, tokens_out=1, cost_usd=0.0, latency_ms=5)
    polls = [_fake_status(502), httpx.ConnectError("reset"), _fake_status(429), done]
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get", AsyncMock(side_effect=polls)), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         patch.object(bc, "_log_usage", AsyncMock()):
        text, _meta = await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision")
    assert text == "кот"


@pytest.mark.asyncio
async def test_poll_errors_past_the_deadline_surface_as_pending_with_job_id(monkeypatch):
    """Если прокси лежит до самого дедлайна — это «ещё не знаю», а не провал:
    id уезжает дальше, и следующая попытка вернётся за результатом."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    times = iter([0.0, 100.0, 100.0])
    monkeypatch.setattr(bc.time, "monotonic", lambda: next(times, 100.0))
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit(job_id=7))), \
         patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=_fake_status(502))), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         pytest.raises(bc.BrokerJobPending) as exc:
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision",
            poll_deadline_s=10.0)
    assert exc.value.job_id == 7


@pytest.mark.asyncio
async def test_poll_client_error_still_fails_on_one_line(monkeypatch):
    """4xx на опросе — не транзиент (кроме 404 и 429). Тело — одной строкой:
    HTML Cloudflare растекался многострочником по логам и triage_error."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_submit())), \
         patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=_fake_status(403))), \
         patch.object(bc.asyncio, "sleep", AsyncMock()), \
         pytest.raises(bc.BrokerCallFailed) as exc:
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision")
    assert "broker poll 403" in str(exc.value)
    assert "\n" not in str(exc.value)
    assert not isinstance(exc.value, bc.BrokerJobPending)


@pytest.mark.asyncio
async def test_submit_error_body_is_one_line_too(monkeypatch):
    """Страница Cloudflare на POST растекалась так же, как на опросе."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(bc, "BROKER_PROJECT_KEY", "aib_prj_xxx")
    monkeypatch.setattr(bc, "_http", None)
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=_fake_status(502))), \
         pytest.raises(bc.BrokerCallFailed) as exc:
        await bc.chat_async_via_broker(
            agent="studio", messages=[{"role": "user", "content": "x"}], capability="vision")
    assert "broker 502" in str(exc.value)
    assert "\n" not in str(exc.value)


@pytest.mark.asyncio
async def test_required_queue_rejection_never_falls_back_to_capability(monkeypatch):
    monkeypatch.setenv("AGENT_QUEUES", "off")
    client = object()
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=client))
    rejected = bc.BrokerCallFailed("queue absent", 404, {"type": "queue_absent", "stage": "before_job"})
    post = AsyncMock(side_effect=rejected)
    monkeypatch.setattr(bc, "_post", post)
    with pytest.raises(bc.BrokerCallFailed, match="queue absent"):
        await bc.chat_async_via_broker(agent="studio", messages=[{"role": "user", "content": "x"}], queue="agent.office", require_queue=True)
    post.assert_awaited_once()
    assert post.await_args.args[:3] == (client, "/v1/jobs", {"queue": "agent.office"})


@pytest.mark.asyncio
@pytest.mark.parametrize("free_only", [True, False])
async def test_first_decision_uses_free_chain_without_model_pin(monkeypatch, free_only):
    monkeypatch.setattr(bc, "BROKER_URL", "https://broker.test")
    monkeypatch.setattr(bc, "_http", None)
    post = AsyncMock(return_value={"job_id": 77})
    monkeypatch.setattr(bc, "_post", post)
    monkeypatch.setattr(bc, "_poll_job", AsyncMock(return_value=("ok", {})))
    await bc.chat_async_via_broker(agent="studio", messages=[{"role": "user", "content": "x"}], free_only=free_only)
    payload = post.await_args.args[-1]
    post.assert_awaited_once()
    assert "model" not in payload
    if free_only:
        assert payload["key_tier"] == "free"
    else:
        assert "key_tier" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["done", "pending"])
async def test_interactive_wait_no_resubmit(monkeypatch, terminal):
    client = AsyncMock()
    client.get.return_value = _fake_poll(terminal, text="ok", poll_after_s=30)
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=client))
    post = AsyncMock(return_value={"job_id": 24, "poll_after_s": 20})
    monkeypatch.setattr(bc, "_post", post)
    monkeypatch.setattr(bc, "_log_usage", AsyncMock())
    call = bc.chat_async_via_broker(agent="studio", messages=[{"role": "user", "content": "x"}], interactive=True, poll_deadline_s=1)
    if terminal == "done":
        assert (await call)[0] == "ok"
    else:
        with pytest.raises(bc.BrokerJobPending):
            await call
    post.assert_awaited_once()
    assert post.await_args.args[-1]["priority"] == "interactive"
    client.get.assert_awaited_once()
    assert 0 < client.get.await_args.kwargs["params"]["wait"] <= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,priority", [({}, None), ({"interactive": True}, "interactive")])
async def test_long_poll_takes_the_answer_at_once_with_a_calm_retry(monkeypatch, extra, priority):
    client = AsyncMock()
    busy = _fake_poll("pending", poll_after_s=30)
    limited = AsyncMock(status_code=429)
    client.get.side_effect = [busy, limited, _fake_poll("done", text="ok")]
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=client))
    post = AsyncMock(return_value={"job_id": 24, "poll_after_s": 20})
    monkeypatch.setattr(bc, "_post", post)
    monkeypatch.setattr(bc, "_log_usage", AsyncMock())
    pause = AsyncMock()
    monkeypatch.setattr(bc.asyncio, "sleep", pause)
    text, _ = await bc.chat_async_via_broker(
        agent="studio", messages=[{"role": "user", "content": "x"}], long_poll=True, **extra)
    assert text == "ok"
    post.assert_awaited_once()
    assert post.await_args.args[-1].get("priority") == priority
    assert [call.args[0] for call in pause.await_args_list] == [0, 2.0, 2.0]
    assert all(call.kwargs["params"] == {"wait": 10.0} for call in client.get.await_args_list)


async def _keyed(monkeypatch, post, *, resume=None, poll=None, queue=None):
    monkeypatch.setattr(bc, "prepare_payload", AsyncMock(return_value={"labels": {"prompt_version": "1"}}))
    monkeypatch.setattr(bc, "_client", AsyncMock())
    monkeypatch.setattr(bc, "_post", post)
    monkeypatch.setattr(bc, "_poll_job", poll or AsyncMock(return_value=("ok", {})))
    return await bc.chat_async_via_broker(
        agent="media-vision", messages=[{"role": "user", "content": "x"}], capability="vision",
        idempotency_key="k", resume_job_id=resume, queue=queue)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,key", [("gone", "k"), ("errored", "k.7"), ("cancelled", "k.7")])
async def test_resubmit_uses_a_key_that_cannot_return_the_failed_job(monkeypatch, outcome, key):
    error = {"gone": bc.BrokerJobGone(7), "errored": bc.BrokerJobErrored(7, "no provider"),
             "cancelled": bc.BrokerJobCancelled(7)}[outcome]
    post = AsyncMock(return_value={"job_id": 8})
    await _keyed(monkeypatch, post, resume=7, poll=AsyncMock(side_effect=[error, ("ok", {})]))
    assert [call.kwargs["idempotency_key"] for call in post.await_args_list] == [key]


@pytest.mark.asyncio
async def test_key_used_with_another_payload_gets_a_derived_one(monkeypatch):
    post = AsyncMock(side_effect=[bc.BrokerCallFailed("broker 409: conflict", 409, None), {"job_id": 8}])
    await _keyed(monkeypatch, post)
    assert [call.kwargs["idempotency_key"] for call in post.await_args_list] == ["k", "k.changed"]


@pytest.mark.asyncio
async def test_absent_queue_falls_back_with_the_same_key(monkeypatch):
    absent = bc.BrokerCallFailed("broker 404", 404, {"type": "queue_absent", "stage": "before_job"})
    post = AsyncMock(side_effect=[absent, {"job_id": 8}])
    monkeypatch.setattr(bc, "queue_usable", lambda _q: True)
    monkeypatch.setattr(bc, "mark_absent", lambda _q: None)
    await _keyed(monkeypatch, post, queue="agent.media-vision")
    assert [(call.args[2], call.kwargs["idempotency_key"]) for call in post.await_args_list] == [
        ({"queue": "agent.media-vision"}, "k"), ({"capability": "vision"}, "k")]


@pytest.mark.asyncio
async def test_lost_answer_of_a_submit_is_repeated_once_with_the_same_key(monkeypatch):
    monkeypatch.setattr(bc.asyncio, "sleep", AsyncMock())
    lost = bc.BrokerCallFailed("broker network: ReadTimeout", code=bc.NETWORK)
    post = AsyncMock(side_effect=[lost, {"job_id": 8}])
    await _keyed(monkeypatch, post)
    assert [call.kwargs["idempotency_key"] for call in post.await_args_list] == ["k", "k"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    bc.BrokerCallFailed("broker network: ", code=None),  # не сбой связи — не повторяем
    bc.BrokerCallFailed("broker 502: bad gateway", 502),  # Брокер ответил — повтор решает вызывающий
])
async def test_other_submit_failures_are_not_repeated_here(monkeypatch, failure):
    post = AsyncMock(side_effect=failure)
    with pytest.raises(bc.BrokerCallFailed):
        await _keyed(monkeypatch, post)
    assert post.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"resume_only": True, "idempotency_key": "k", "require_queue": True, "queue": "q"}])
async def test_cancelled_job_is_not_replaced_for_other_callers(monkeypatch, options):
    """The dispatcher, finance and the PM get the same failure as before, not a new job."""
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=AsyncMock(
        get=AsyncMock(return_value=_fake_poll("cancelled")))))
    monkeypatch.setattr(bc, "_post", post := AsyncMock())
    monkeypatch.setattr("vera_shared.llm.broker_jobs.asyncio.sleep", AsyncMock())
    with pytest.raises(bc.BrokerCallFailed, match="job 7 unexpected status: 'cancelled'") as exc:
        await bc.chat_async_via_broker(agent="office", messages=[{"role": "user", "content": "x"}],
                                       capability="chat:fast", resume_job_id=7, **options)
    assert not isinstance(exc.value, bc.BrokerJobErrored)
    post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_s,own,ceiling", [
    (300, None, 300.0), (None, None, 120.0), (40, None, 120.0), (300, 15.0, 15.0)])
async def test_an_agent_chain_is_awaited_as_long_as_the_broker_says(monkeypatch, wait_s, own, ceiling):
    """24.12: цепочка 90+60+30 с дольше общего потолка 120 с — ответ последней модели терялся."""
    monkeypatch.setattr(bc, "JOB_POLL_DEADLINE_S", 120.0)
    monkeypatch.setattr(bc, "prepare_payload", AsyncMock(return_value={"labels": {"prompt_version": "1"}}))
    monkeypatch.setattr(bc, "_client", AsyncMock())
    post = AsyncMock(return_value={"job_id": 1, "wait_s": wait_s})
    monkeypatch.setattr(bc, "_post", post)
    poll = AsyncMock(return_value=("ok", {}))
    monkeypatch.setattr(bc, "_poll_job", poll)
    await bc.chat_async_via_broker(agent="memory-judge", messages=[{"role": "user", "content": "x"}],
                                   queue="agent.memory", poll_deadline_s=own)
    post.assert_awaited_once()
    assert ceiling in [*poll.await_args.args, *poll.await_args.kwargs.values()]


# ─── DB-08: сроки, повтор отправки, срочный опрос ──────────────────────────

SECRET = "секрет владельца"


def _transport(monkeypatch, handler):
    """Настоящий httpx до транспорта: заголовки и исключения — как в бою, сеть — подставная."""
    monkeypatch.setattr(bc, "BROKER_URL", "https://broker.invalid")
    monkeypatch.setattr(bc, "prepare_payload", AsyncMock(side_effect=lambda _agent, payload, **_kw: {
        **payload, "labels": {"agent": "studio", "prompt_version": "1"}}))
    monkeypatch.setattr(bc, "_poll_job", AsyncMock(return_value=("ok", {})))
    monkeypatch.setattr(bc.asyncio, "sleep", AsyncMock())
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=http))
    return http


def _ask(**options):
    return bc.chat_async_via_broker(agent="studio", messages=[{"role": "user", "content": SECRET}], **options)


@pytest.mark.asyncio
async def test_connect_has_its_own_short_timeout(monkeypatch):
    """Один срок 120 с на всё держал вызов к недоступному хосту две минуты."""
    monkeypatch.setattr(bc, "_http", None)
    client = await bc._client()
    try:
        timeout = client.timeout
        assert timeout.connect == bc.BROKER_CONNECT_TIMEOUT_S == 5.0
        assert (timeout.read, timeout.write) == (bc.BROKER_TIMEOUT_S, bc.BROKER_WRITE_TIMEOUT_S)
        assert timeout.read > LONG_POLL_S  # длинный опрос не обрывается сроком чтения
        assert timeout.pool is not None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_unreachable_host_fails_at_once_and_is_not_repeated(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.ConnectTimeout("connect timed out", request=request)

    async with _transport(monkeypatch, handler):
        with pytest.raises(bc.BrokerCallFailed) as exc:
            await _ask()
    assert len(seen) == 1                      # запрос не ушёл — ещё 5 с ждать незачем
    assert exc.value.code == bc.UNREACHABLE
    assert outage.is_outage_error(str(exc.value), code=exc.value.code)
    assert SECRET not in str(exc.value)


class _FakeBroker:
    """Правило Брокера (`services/deep_jobs.py`): ключ возвращает своё задание в любом состоянии и
    выключает поиск одинаковых; без ключа возвращается такое же, но только незавершённое задание."""

    def __init__(self, *lost, finish_before_answer=False):
        self.lost = list(lost)              # чем оборвать очередные ответы: задание уже принято
        self.finish_before_answer = finish_before_answer
        self.jobs: list[dict] = []
        self.keys: list[str | None] = []

    def __call__(self, request):
        key, body = request.headers.get("Idempotency-Key"), request.content
        self.keys.append(key)
        found = next((job for job in self.jobs if (
            job["key"] == key if key else job["body"] == body and not job["done"])), None)
        if found is None:
            found = {"id": len(self.jobs) + 1, "key": key, "body": body, "done": False}
            self.jobs.append(found)
        elif found["body"] != body:
            return httpx.Response(409, json={"detail": {"error": "idempotency_key_conflict"}})
        if self.lost:
            found["done"] = self.finish_before_answer
            raise self.lost.pop(0)("connection dropped", request=request)
        return httpx.Response(202, json={"job_id": found["id"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "caller-key"])
async def test_repeat_of_the_caller_after_pending_returns_the_same_job(monkeypatch, key):
    """Триаж после LLMJobPending отправляет событие снова: новое задание было бы оплачено ещё раз."""
    broker = _FakeBroker()
    options = {"idempotency_key": key} if key else {}
    async with _transport(monkeypatch, broker):
        monkeypatch.setattr(bc, "_poll_job", AsyncMock(side_effect=bc.BrokerJobPending(1, 120)))
        for _ in range(2):
            with pytest.raises(bc.BrokerJobPending):
                await _ask(**options)
    assert broker.keys == [key, key]
    assert len(broker.jobs) == 1
    assert [call.args[1] for call in bc._poll_job.await_args_list] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("key,lost", [
    (None, httpx.RemoteProtocolError), (None, httpx.ReadError),
    ("caller-key", httpx.RemoteProtocolError), ("caller-key", httpx.ReadTimeout),
])
async def test_answer_lost_after_send_does_not_make_a_second_job(monkeypatch, caplog, key, lost):
    broker = _FakeBroker(lost)
    with caplog.at_level("INFO"):
        async with _transport(monkeypatch, broker):
            text, _ = await _ask(**({"idempotency_key": key} if key else {}))
    assert text == "ok"
    assert broker.keys == [key, key]
    assert len(broker.jobs) == 1
    assert bc._poll_job.await_args.args[1] == 1
    assert SECRET not in caplog.text                   # содержимое запроса в журнал не попадает


@pytest.mark.asyncio
async def test_a_key_returns_even_a_finished_job(monkeypatch):
    broker = _FakeBroker(httpx.ReadTimeout, finish_before_answer=True)
    async with _transport(monkeypatch, broker):
        await _ask(idempotency_key="caller-key")
    assert broker.keys == ["caller-key"] * 2 and len(broker.jobs) == 1


@pytest.mark.asyncio
async def test_read_timeout_without_a_key_is_not_repeated(monkeypatch):
    """За срок чтения задание обычно уже посчитано: Брокер не нашёл бы его и создал второе."""
    broker = _FakeBroker(httpx.ReadTimeout, finish_before_answer=True)
    async with _transport(monkeypatch, broker):
        with pytest.raises(bc.BrokerCallFailed) as exc:
            await _ask()
    assert exc.value.code == bc.NETWORK
    assert broker.keys == [None] and len(broker.jobs) == 1


@pytest.mark.asyncio
async def test_conflict_without_a_key_never_invents_one(monkeypatch):
    keys = []

    def handler(request):
        keys.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(409, json={"detail": "conflict"})

    async with _transport(monkeypatch, handler):
        with pytest.raises(bc.BrokerCallFailed):
            await _ask()
    assert keys == [None]


@pytest.mark.asyncio
async def test_full_local_pool_is_not_repeated_and_not_blamed_on_the_broker(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.PoolTimeout("no free connection", request=request)

    async with _transport(monkeypatch, handler):
        with pytest.raises(bc.BrokerCallFailed) as exc:
            await _ask(idempotency_key="k")
    assert len(seen) == 1
    assert exc.value.code == bc.LOCAL_POOL
    assert not outage.is_outage_error(str(exc.value), code=exc.value.code)


@pytest.mark.asyncio
async def test_embed_keeps_the_long_read_timeout(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"embeddings": [[0.1]]})

    monkeypatch.setattr(bc, "get_agent", AsyncMock(
        return_value={"id": "embedding", "version": 1, "name": "n", "prompt": "p"}))
    monkeypatch.setattr(bc, "_log_usage", AsyncMock())
    async with _transport(monkeypatch, handler):
        assert await bc.embed_via_broker("x") == [[0.1]]
    assert seen[0]["read"] == bc.BROKER_EMBED_TIMEOUT_S >= 120
    assert seen[0]["connect"] == bc.BROKER_CONNECT_TIMEOUT_S


@pytest.mark.asyncio
async def test_submit_is_repeated_only_once_and_the_caller_sees_one_failure(monkeypatch):
    """Число попыток у вызывающего прежнее: одна ошибка на вызов, внутри — один повтор."""
    keys = []

    def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        raise httpx.ReadTimeout("read timed out", request=request)

    async with _transport(monkeypatch, handler):
        with pytest.raises(bc.BrokerCallFailed) as exc:
            await _ask(idempotency_key="k")
    assert keys == ["k", "k"]
    assert exc.value.code == bc.NETWORK


@pytest.mark.asyncio
async def test_conflict_after_a_repeat_never_makes_a_second_job(monkeypatch):
    """409 после повтора — не «другой запрос под этим ключом»: первая попытка могла создать
    задание. Производный ключ создал бы второе."""
    keys = []

    def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        if len(keys) == 1:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(409, json={"detail": "conflict"})

    async with _transport(monkeypatch, handler):
        with pytest.raises(bc.BrokerCallFailed) as exc:
            await _ask(idempotency_key="k")
    assert keys == ["k", "k"] and exc.value.status == 409


@pytest.mark.asyncio
async def test_required_queue_submit_is_repeated_under_the_same_key(monkeypatch):
    keys = []

    def handler(request):
        keys.append((request.url.params["queue"], request.headers["Idempotency-Key"]))
        if len(keys) == 1:
            raise httpx.WriteError("broken pipe", request=request)
        return httpx.Response(202, json={"job_id": 6})

    async with _transport(monkeypatch, handler):
        await _ask(queue="agent.office", require_queue=True, idempotency_key="pm-1")
    assert keys == [("agent.office", "pm-1"), ("agent.office", "pm-1")]


def _urgent(monkeypatch, polls):
    client = AsyncMock()
    client.get.side_effect = polls
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=client))
    monkeypatch.setattr(bc, "_post", AsyncMock(return_value={"job_id": 24}))
    monkeypatch.setattr(bc, "_log_usage", AsyncMock())
    pause = AsyncMock()
    monkeypatch.setattr(bc.asyncio, "sleep", pause)
    return pause


@pytest.mark.asyncio
async def test_urgent_poll_backs_off_while_the_broker_fails(monkeypatch):
    """Раньше срочный опрос бил в лежащий Брокер каждые 0,25 с."""
    pause = _urgent(monkeypatch, [_fake_status(502), httpx.ConnectError("reset"), _fake_status(503),
                                  _fake_status(502), _fake_status(429), _fake_poll("done", text="ok")])
    text, _ = await _ask(interactive=True)
    assert text == "ok"
    assert [call.args[0] for call in pause.await_args_list] == [0, 0.25, 0.5, 1.0, 2.0, 2.0]


@pytest.mark.asyncio
async def test_urgent_poll_starts_short_again_after_the_broker_answers(monkeypatch):
    pause = _urgent(monkeypatch, [_fake_status(502), _fake_poll("pending"), _fake_status(502),
                                  _fake_poll("done", text="ok")])
    assert (await _ask(interactive=True))[0] == "ok"
    assert [call.args[0] for call in pause.await_args_list] == [0, 0.25, 0.5, 0.25]
