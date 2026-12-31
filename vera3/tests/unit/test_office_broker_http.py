"""HTTP-клиент порта брокера (profile=agent-executor) и чистый перевод событий в отчёт."""
from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest
from vera_shared.office.executors.broker_http import (
    HttpBrokerJobs,
    _event_at,
    refusal_for,
)
from vera_shared.office.executors.broker_port import (
    BrokerEvent,
    BrokerRefused,
    BrokerRunRequest,
)
from vera_shared.office.executors.broker_progress import (
    checkpoint_note,
    outcome_of,
    progress_text,
)
from vera_shared.office.executors.broker_prompt import MUAI_COMPLETION

pytestmark = pytest.mark.asyncio
KEY = "aib_test_executor_key"


def _client(handler) -> HttpBrokerJobs:
    return HttpBrokerJobs("http://broker.test", KEY, transport=httpx.MockTransport(handler))


async def test_submit_sends_the_profile_and_project_with_its_own_key(sqlite_db) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202, json={"run_id": 7, "status": "pending"})

    run_id = await _client(handler).submit(BrokerRunRequest(
        "agent:claude", "acc", "office", "t1", "do it", "office:main:t1:3",
        model="claude-sonnet-5-5", answer_versions={"1": 2}))
    body = json.loads(seen[0].content)
    assert seen[0].headers["X-Agent-Id"] == "office_executor"
    assert seen[0].headers["X-Prompt-Version"] == "0"
    assert "do it" in body["prompt"] and "t1" in body["prompt"]
    assert run_id == 7 and seen[0].url.path == "/v1/agent/runs"
    assert (body["profile"], body["project_key"], body["idempotency_key"]) == (
        "agent-executor", "office", "office:main:t1:3")
    assert body["model"] == "claude-sonnet-5-5"
    assert not {"base_branch", "base_sha", "answer_versions"} & set(body)
    assert "allowed_tools" not in body and seen[0].headers["X-Project-Key"] == KEY


async def test_submit_names_the_branch_to_continue(sqlite_db) -> None:
    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(202, json={"run_id": 7, "status": "pending"})

    await _client(handler).submit(BrokerRunRequest(
        "agent:claude", "acc", "office", "t1", "do it", "k", base_branch="office/office/run-7", base_sha="a" * 40))
    assert (sent[0]["base_branch"], sent[0]["base_sha"]) == ("office/office/run-7", "a" * 40)


@pytest.mark.parametrize(("status", "text", "no_run"), [
    (400, "session_id was not produced by a previous run of this project", True),
    (409, "project_workspace_busy", True),
    (409, "session_id is in use by a run that has not finished", False),
    (409, "idempotency_key already used with a different payload", False), (502, "", False)])
async def test_only_a_sure_answer_means_there_is_no_run(sqlite_db, status, text, no_run) -> None:
    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(status, json={"detail": text})

    with pytest.raises(BrokerRefused) as refused:
        await _client(handler).submit(BrokerRunRequest(
            "agent:claude", "acc", "office", "t1", "do it", "k", session_id="s-1", effort="high"))
    assert (sent[0]["session_id"], sent[0]["effort"]) == ("s-1", "high") and refused.value.no_run is no_run


async def test_capacity_and_events_are_parsed() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/capacity"):
            return httpx.Response(200, json={"enabled": True, "slots": 2, "in_flight": 1,
                                             "waiting_quota": 0, "free": 1,
                                             "projects": ["office"]})
        return httpx.Response(200, json={"run_id": 7, "next_after_seq": 2, "finished": False,
                                         "events": [{"seq": 2, "ts": "2026-12-23T10:41:39.5", "type": "run.started",
                                                     "payload": {}}]})

    c = _client(handler)
    cap = await c.capacity("agent:claude")
    batch = await c.events(7, 1)
    assert (cap.free, cap.projects) == (1, frozenset({"office"}))
    assert (batch.next_after_seq, batch.events[0].type) == (2, "run.started")
    assert batch.events[0].at == datetime(2026, 12, 23, 10, 41, 39, 500_000)
    assert [_event_at(raw) for raw in ("x", None, 5, "9" * 65)] == [None] * 4


async def test_refusal_is_a_code_without_the_key_or_response_text(sqlite_db) -> None:
    c = _client(lambda req: httpx.Response(409, text=f"project_workspace_busy {KEY}"))
    with pytest.raises(BrokerRefused) as caught:
        await c.submit(BrokerRunRequest("agent:claude", "a", "office", "t", "p", "k"))
    assert caught.value.code == "busy" and KEY not in str(caught.value)
    assert [refusal_for(s) for s in (403, 422, 429, 503, 500)] == [
        "not_allowed", "no_repo", "quota", "disabled", "unavailable"]


async def test_capacity_503_is_disabled_and_not_busy() -> None:
    from vera_shared.office.executors.broker_decline import refusal_decline

    c = _client(lambda req: httpx.Response(503, text="profile disabled"))
    with pytest.raises(BrokerRefused) as caught:
        await c.capacity("agent:claude")
    assert caught.value.code == "disabled" and refusal_decline(caught.value.code) == "disabled"


async def test_workspace_check_sends_the_nonce_and_a_bad_body_is_a_refusal() -> None:
    seen: list[httpx.Request] = []
    reply = {"project_key": "office", "repo": "o/r", "branch": "master", "local_head": "a" * 40,
             "remote_head": "a" * 40, "nonce": "n1"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=reply)

    check = await _client(handler).workspace_check("agent:codex", "office", "n1")
    assert (seen[0].method, seen[0].url.path) == ("POST", "/v1/agent/executor/workspace-check")
    assert json.loads(seen[0].content) == {
        "capability": "agent:codex", "project_key": "office", "nonce": "n1"}
    assert (check.repo, check.local_head, check.nonce) == ("o/r", "a" * 40, "n1")
    for response, code in ((httpx.Response(200, text="<html>"), "unavailable"),
                           (httpx.Response(404), "unavailable"), (httpx.Response(409), "busy")):
        with pytest.raises(BrokerRefused) as caught:
            await _client(lambda req, r=response: r).workspace_check("agent:codex", "office", "n1")
        assert caught.value.code == code


@pytest.mark.parametrize(("status", "headers", "code", "after"), [
    (422, {}, "bad_request", None), (429, {"Retry-After": "7"}, "quota", 7),
    (429, {"Retry-After": "999999"}, "quota", 3600),
    (429, {"Retry-After": "9" * 5000}, "quota", 3600),
    (429, {"Retry-After": "soon"}, "quota", None), (502, {}, "git_failed", None),
    (503, {}, "unavailable", None), (504, {}, "timeout", None),
])
async def test_workspace_check_refusals_keep_their_own_meaning(status, headers, code,
                                                               after) -> None:
    c = _client(lambda req: httpx.Response(status, headers=headers, text=KEY))
    with pytest.raises(BrokerRefused) as caught:
        await c.workspace_check("agent:codex", "office", "n1")
    assert (caught.value.code, caught.value.retry_after_s) == (code, after)
    assert KEY not in str(caught.value)


async def test_publishing_is_progress_but_never_an_outcome() -> None:
    made = {"branch": "office/office/run-5", "head_sha": "b" * 40, "files": 1}
    events = [BrokerEvent(1, "workspace.publishing", made)]
    assert "результата ещё нет" in (progress_text(events) or "")
    assert outcome_of(events) is None
    lost = BrokerEvent(2, "workspace.published",
                       {**made, "error_class": "workspace_publish_unconfirmed"})
    assert "неизвестно" in (progress_text([lost]) or "")


async def test_terminal_event_wins_over_an_earlier_quota_wait() -> None:
    out = outcome_of([BrokerEvent(1, "run.waiting_quota", {"not_before": "x"}),
                      BrokerEvent(2, "run.completed", {"final_text": "done"})])
    assert out is not None and out.kind == "completed"


async def test_plain_http_or_missing_key_is_refused(monkeypatch) -> None:
    monkeypatch.delenv("OFFICE_BROKER_EXECUTOR_KEY", raising=False)
    with pytest.raises(ValueError):
        HttpBrokerJobs("http://broker.example", KEY)
    with pytest.raises(ValueError):
        HttpBrokerJobs("https://broker.example")


async def test_progress_skips_model_text_and_outcome_finds_the_end() -> None:
    events = [BrokerEvent(1, "run.started"), BrokerEvent(2, "message.delta", {"text": "x"}),
              BrokerEvent(3, "file.changed", {"path": "a.py", "action": "created"}),
              BrokerEvent(4, "run.failed", {"error_class": "adapter_error", "message": "m"})]
    assert progress_text(events) == "broker: прогон начат\nbroker: файл created a.py"
    assert progress_text([BrokerEvent(1, "usage")]) is None
    out = outcome_of(events)
    assert (out.kind, out.detail) == ("failed", "adapter_error: m")
    assert checkpoint_note(5, 4, out) == "checkpoint: broker run 5, seq 4, failed — adapter_error: m"


@pytest.mark.parametrize("project", ["muai", "office"])
async def test_completion_reaches_broker_with_saved_studio_prompt(
        monkeypatch: pytest.MonkeyPatch, project: str) -> None:
    import vera_shared.office.executors.broker_http as module

    async def saved_agent(agent_id: str, *, runtime: bool) -> dict:
        assert agent_id == "office_executor" and runtime
        return {"id": agent_id, "version": 12, "prompt": "Сохранённое поручение"}

    monkeypatch.setattr(module, "get_agent", saved_agent)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202, json={"run_id": 8})

    await _client(handler).submit(BrokerRunRequest(
        "agent:codex", "acc", project, "t1", "Измени поведение", "k"))
    body = json.loads(seen[0].content)
    assert body["prompt"].startswith("Сохранённое поручение")
    assert seen[0].headers["X-Prompt-Version"] == "12"
    assert body["project_key"] == project
    assert (MUAI_COMPLETION in body["prompt"]) is (project == "muai")
    if project == "muai":
        assert body["prompt"].endswith(MUAI_COMPLETION)
        assert "bash vera3/scripts/preflight.sh --quick в git-каталоге" in body["prompt"]
        assert "Без git" in body["prompt"]
        assert "ruff с правилами ci_gate_ruff.sh" in body["prompt"]
        assert "vulture с параметрами ci_gate_vulture.sh" in body["prompt"]
        assert "сверь обновление vera3/docs и имён в документации" in body["prompt"]
        assert "Недоступные проверки и инструменты перечисли PM" in body["prompt"]
        assert "ничего не устанавливай" in body["prompt"]
        assert "tests/unit/test_docs_index.py" in body["prompt"]
        assert "не создавай его в vera3/docs" in body["prompt"]
        assert "В этом каталоге без git его не выполняй" not in body["prompt"]
