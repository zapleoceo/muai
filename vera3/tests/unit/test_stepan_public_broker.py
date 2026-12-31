"""Synthetic /v1/jobs responses only. No personal client or external transport."""
import json

import httpx
import pytest
from dashboard import stepan_public_broker as broker

pytestmark = pytest.mark.asyncio
MODEL = "codex-sub/gpt-6.1-sol"
MESSAGES = [{"role": "system", "content": "synthetic prompt"}, {"role": "user", "content": "hello"}]


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("BROKER_URL", "https://broker.invalid/")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "private")
    monkeypatch.setenv("STEPAN_PUBLIC_BROKER_PROJECT_KEY", "public")
    requests = []
    result = {"job_id": 17, "status": "done", "text": " answer ", "provider": "codex-sub",
              "billing_type": "subscription", "model": MODEL}

    def handle(request):
        requests.append(request)
        assert request.headers["X-Project-Key"] == "public"
        if request.method == "POST":
            return httpx.Response(202, json={"job_id": 17, "poll_url": "https://other.invalid"})
        return httpx.Response(200, json=result)

    monkeypatch.setattr(broker, "AsyncClient", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(handle), **kw))
    return requests, result


async def test_isolated_subscription(fake):
    requests, _ = fake
    assert await broker.reply(MESSAGES, MODEL) == "answer"
    submit, poll = requests
    assert submit.url.params == httpx.QueryParams(capability="chat:fast")
    assert json.loads(submit.content) == {"messages": MESSAGES, "workflow": "stepan.public",
                                          "model": MODEL, "strict_provider": True, "no_shell": True,
                                          "key_tier": "subscription"}
    assert poll.url.host == "broker.invalid" and poll.url.path == "/v1/jobs/17"


@pytest.mark.parametrize(("name", "value"), [
    ("BROKER_URL", ""), ("STEPAN_PUBLIC_BROKER_PROJECT_KEY", ""),
    ("STEPAN_PUBLIC_BROKER_PROJECT_KEY", " private "),
])
async def test_invalid_configuration_never_submits(fake, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError):
        await broker.reply(MESSAGES, MODEL)
    assert not fake[0]


@pytest.mark.parametrize("model", ["", "openai/paid"])
async def test_reject_model(fake, model):
    with pytest.raises(RuntimeError):
        await broker.reply(MESSAGES, model)
    assert not fake[0]


async def test_no_tool_history(fake):
    with pytest.raises(RuntimeError):
        await broker.reply([MESSAGES[0], {"role": "tool", "content": "x"}, MESSAGES[1]], MODEL)
    assert not fake[0]


@pytest.mark.parametrize("change", [
    {"job_id": 18}, {"cost_usd": 0.1}, {"provider": "openai"}, {"billing_type": "api"}, {"key_tier": "paid"},
    {"model": "codex-sub/other"}, {"tool_calls": [{}]}, {"text": " "},
    {"status": "error", "error": "synthetic prompt"},
])
async def test_unsafe_result_never_resubmits_or_logs(fake, change, caplog):
    requests, result = fake
    result.update(change)
    with pytest.raises(RuntimeError, match="^Stepan broker unavailable$") as caught:
        await broker.reply(MESSAGES, MODEL)
    assert caught.value.__context__ is None
    assert "synthetic prompt" not in caplog.text
    assert [r.method for r in requests] == ["POST", "GET"]
