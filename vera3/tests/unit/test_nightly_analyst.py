"""Проверки на локальном реестре без вызова моделей."""
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from vera_shared.llm import nightly_analyst as na

_INFO = {"queue": "agent.office.nightly", "version": 1, "ready": True}
_LABEL = {"key": "tool:vera:triage-batch", "kind": "tool", "label": "Группа событий"}
_NOTE = {"kind": "note", "feedback": "Проверь пароль: dummy12345", "project": None,
         "agents": ["triage-batch"], "id": "A"}
_SELECT = {"prompts": [_LABEL], "feedback": [_NOTE]}
_PROPOSE = {"prompt": {**_LABEL, "text": "Прочти {n} сообщений"},
            "feedback": [{**_NOTE, "context": "Контекст"}]}
_TARGET = {"key": _LABEL["key"], "ids": ["A"]}
_ANSWER = {"reason": "Пропущены поручения", "text": "Прочти {n} сообщений и выдели поручения"}


def _job(provider="codex-sub", model="gpt-6.2-astra"):
    route = {"provider": provider, "model": f"{provider}/{model}"}
    return {"status": "done", "job_id": 13, "model_served": model, "route": {**_INFO, "chosen": route},
            "billing_type": "subscription", **route}


@pytest.mark.asyncio
async def test_only_subscription_queue_and_shared_prefix(sqlite_db, monkeypatch):
    sent = []
    readiness = dict(_INFO)

    def respond(request):
        if request.method == "GET":
            assert request.url.path == "/v1/queues/agent.office.nightly/readiness"
            assert dict(request.url.params) == {"require_subscription": "true"}
            return httpx.Response(200, json=readiness)
        assert request.url.path == "/v1/jobs"
        assert dict(request.url.params) == {"queue": _INFO["queue"]}
        sent.append(json.loads(request.content))
        return httpx.Response(202, json={"job_id": 13})

    targets = {"targets": [_TARGET]}
    replies = [{**_job(), "text": json.dumps(targets)},
               {**_job("claude-sub", "claude-opus-5-5"), "model_served": None, "text": json.dumps(_ANSWER)},
               {**_job(), "text": '{"targets":[]}'}, {**_job(), "key_tier": "paid", "text": '{"targets":[]}'}]
    monkeypatch.setattr(na, "poll_job", AsyncMock(side_effect=replies))
    monkeypatch.setattr(na, "save_receipt", AsyncMock())
    monkeypatch.setattr(na.broker, "BROKER_URL", "https://example.invalid")
    monkeypatch.setattr(na.broker, "broker_enabled", lambda: True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(na.broker, "_client", AsyncMock(return_value=client))
        for change in ({"ready": False}, {"queue": "another"}, {"version": 3}, {"version": True}):
            readiness.update({**_INFO, **change})
            with pytest.raises(RuntimeError):
                await na.ask("select", _SELECT)
        assert not sent
        readiness.update(_INFO)
        assert await na.ask("select", _SELECT) == targets
        assert await na.ask("propose", _PROPOSE) == _ANSWER
        assert sent[0]["messages"][0] == sent[1]["messages"][0]
        assert "Ты анализируешь замечания" in sent[0]["messages"][0]["content"]
        assert "Контекст" not in sent[1]["messages"][0]["content"]
        assert json.loads(sent[0]["messages"][1]["content"])["prompts"] == [_LABEL]
        assert "dummy12345" not in str(sent)
        assert (await na.registry.get_agent("triage-batch"))["version"] == 0
        await na.registry.save_prompt("nightly-analyst", "Проверяй основания", 0)
        assert await na.ask("select", _SELECT) == {"targets": []}
        assert sent[2]["messages"][0]["content"].endswith("Проверяй основания")
        assert sent[2]["labels"]["tool_version"] == "1"
        with pytest.raises(RuntimeError):
            await na.ask("select", _SELECT)
    assert len(sent) == 4 and na.save_receipt.await_count == 4
    for message in sent:
        assert not {"model", "key_tier", "tools", "capability"} & message.keys()
        assert message["labels"]["employee"] == "analyst"
        assert message["labels"]["agent"] == "nightly-analyst"
        assert message["workflow"] == "office.nightly"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_both_versions_of_the_queue_are_accepted(sqlite_db, monkeypatch, version):
    """Пульт выходит раньше Брокера, поэтому до и после выпуска работает с обеими версиями."""
    info = {**_INFO, "version": version}

    def respond(request):
        return httpx.Response(200, json=info) if request.method == "GET" else httpx.Response(202, json={"job_id": 13})

    reply = _job("opencode-sub", "glm-5.4") if version == 2 else _job()
    reply["route"]["version"] = version
    monkeypatch.setattr(na, "poll_job", AsyncMock(return_value={**reply, "text": '{"targets":[]}'}))
    monkeypatch.setattr(na, "save_receipt", AsyncMock())
    monkeypatch.setattr(na.broker, "BROKER_URL", "https://example.invalid")
    monkeypatch.setattr(na.broker, "broker_enabled", lambda: True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(na.broker, "_client", AsyncMock(return_value=client))
        assert await na.ask("select", _SELECT) == {"targets": []}
    assert na.save_receipt.await_args.kwargs["success"] is True


def test_version_one_rejects_opencode_receipt() -> None:
    assert not na._verified(_job("opencode-sub", "glm-5.4"), 1)


@pytest.mark.parametrize("change", [
    {"provider": "openai"}, {"model_served": "glm-5.4"}, {"model_served": "gpt-6.2-sol"}, {"billing_type": "paid"},
    {"billed_usd": 1}, {"route": {}}, {"route": {**_INFO, "chosen": {"provider": "codex-sub"}}},
    {"tool_calls": [{}]}, {"finish_reason": "length"}, {"refusal": "denied"},
])
def test_invalid_proof(change):
    assert not na._verified({**_job(), **change}, 1)


@pytest.mark.parametrize("result", [
    {"targets": [_TARGET, _TARGET]}, {"targets": [{**_TARGET, "ids": ["A", "A"]}]},
    {"targets": [{**_TARGET, "key": "unknown"}]}, {"targets": [{**_TARGET, "ids": ["unknown"]}]},
    {"targets": [_TARGET], "apply": True}, {"targets": [{**_TARGET, "ids": []}]},
])
def test_invalid_selection(result):
    with pytest.raises(ValueError):
        na._answer(na._Select.model_validate(_SELECT), json.dumps(result))


@pytest.mark.parametrize("reply", [
    '{"reason":"x","text":"Лишились переменной"}', '{"reason":"x","reason":"y","text":"{n}"}',
    '{"reason":"","text":"{n}"}', '{"reason":"x","text":"{n}","apply":true}', 'ответ: {}',
    '{"reason":"x","text":"{n} {n}"}', '{"reason":"x","text":"{n} password: dummy12345"}',
])
def test_invalid_suggestion(reply):
    with pytest.raises(ValueError):
        na._answer(na._Propose.model_validate(_PROPOSE), reply)


@pytest.mark.asyncio
async def test_invalid_input_no_network(monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(na, "_request", request)
    for step, data in (("apply", _PROPOSE), ("select", _PROPOSE), ("propose", _SELECT),
                       ("select", {**_SELECT, "feedback": [_NOTE] * 26})):
        with pytest.raises(ValueError):
            await na.ask(step, data)
    request.assert_not_awaited()
    blank = {"reason": "", "text": ""}
    assert na._answer(na._Propose.model_validate(_PROPOSE), json.dumps(blank)) == blank


def test_full_batch_keeps_all_references_for_one_proposal():
    notes = [{**_NOTE, "id": str(i)} for i in range(51)]
    source = na._Select.model_validate({**_SELECT, "feedback": notes[:25]})
    selected = {"targets": [{**_TARGET, "ids": [row["id"] for row in notes[:25]]}]}
    assert na._answer(source, json.dumps(selected)) == selected
    details = [{**row, "context": "Контекст"} for row in notes]
    proposal = na._Propose.model_validate({**_PROPOSE, "feedback": details[:50]})
    assert na._answer(proposal, json.dumps(_ANSWER)) == _ANSWER
    with pytest.raises(ValueError):
        na._Propose.model_validate({**_PROPOSE, "feedback": details})
