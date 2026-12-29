"""D1 Сервер-диспетчер: режим, правила, промпт, разбор ответа, SLA от получения, вызов очереди."""
import json
import logging
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from server_dispatcher import mode
from server_dispatcher.queue_client import (
    QueueClient,
    QueueResult,
    broker_http,
    classify_refusal,
)
from vera_shared.db.models_console import ConsolePrefRow, ConsoleStudioItemRow
from vera_shared.inbox.contracts import REACTIONS, InboxItem
from vera_shared.inbox.dispatch_core.context_client import ContextClient, ContextResult
from vera_shared.inbox.dispatch_core.decide import Ports, decide
from vera_shared.inbox.dispatch_core.decide_row import _route
from vera_shared.inbox.dispatch_core.owner_rules import (
    DEFAULT_RULES,
    PREFS_KEY,
    OwnerRules,
    load_owner_rules,
)
from vera_shared.inbox.dispatch_core.prompt import build_prompt
from vera_shared.inbox.dispatch_core.rules import by_rule
from vera_shared.inbox.dispatch_core.trace import SLA_MS, Trace, sla_state
from vera_shared.inbox.dispatch_core.verdict import (
    RESPONSE_FORMAT,
    RESULT_CHARS,
    BadVerdict,
    parse_verdict,
)

T0 = datetime(2026, 12, 19, 10, 0, 0)
SECRET_TEXT = "пароль hunter2 от банка"
OK_VERDICT = json.dumps({"reaction": "reply_needed", "summary": "Просит счёт", "reason": "вопрос",
                         "needs_reply": True, "task": None, "same_task_id": None, "confidence": 0.8})


def item(**over) -> InboxItem:
    base = {"id": 7, "source_kind": "event", "source_ref": "501", "source": "telegram",
            "account": "me", "received_at": T0, "occurred_at": T0, "kind": "message",
            "status": "new", "reaction": None, "decision": None, "summary": None, "reason": None,
            "thread_key": None, "task_id": None, "decided_at": None, "decided_by": None,
            "decision_ms": None, "sla_state": None, "job_state": None, "updated_at": T0}
    return InboxItem(**{**base, **over})


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class FakeContext:
    def __init__(self, clock: Clock | None = None, cost_ms: int = 0) -> None:
        self.calls: list[int] = []
        self.clock, self.cost_ms = clock, cost_ms

    async def event(self, event_id: int, budget_ms: int) -> ContextResult:
        self.calls.append(budget_ms)
        if self.clock:
            self.clock.at += timedelta(milliseconds=self.cost_ms)
        thread = [{"event_id": event_id, "at": "x", "author": "Анна", "text": SECRET_TEXT}]
        return ContextResult({"thread": thread, "author": {"name": "Анна", "role": "client_of"},
                              "open_tasks": [], "degraded": False}, "ok")


class FakeQueue:
    queue = "agent.office"

    def __init__(self, result: QueueResult) -> None:
        self.result, self.calls = result, []

    async def readiness_error(self) -> str | None:
        return None

    async def ask(self, messages, deadline_s, idem_key):
        self.calls.append((messages, deadline_s, idem_key))
        return self.result


async def _rules() -> OwnerRules:
    return OwnerRules(text=DEFAULT_RULES, version="v1", origin="default")


def ports(queue: FakeQueue, clock: Clock, context: FakeContext | None = None) -> Ports:
    return Ports(context=context or FakeContext(), queue=queue, owner_rules=_rules, clock=clock)


def ok_result(text: str = OK_VERDICT) -> QueueResult:
    route = {"queue": "agent.office", "version": 3,
             "steps": [{"provider": "groq", "model": "m1", "ms": 900, "outcome": "timeout"},
                       {"provider": "openai", "model": "m2", "ms": 700, "outcome": "ok"}],
             "chosen": {"provider": "openai", "model": "m2"}}
    return QueueResult("ok", 1600, text=text, route=route)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv(mode.ENV, raising=False)
    assert mode.dispatcher_mode() == "off"
    for value, expected in (("live", "live"), (" LIVE ", "live"), ("shadow", "off"), ("on", "off"),
                            ("yes", "off"), ("", "off")):
        monkeypatch.setenv(mode.ENV, value)
        assert mode.dispatcher_mode() == expected


def test_rules_without_model():
    assert by_rule(item(source_kind="transaction"), T0).reaction == "to_finance"
    assert by_rule(item(task_id="vera-inbox-1"), T0).rule == "linked"
    assert by_rule(item(kind="notification"), T0).reaction == "no_action"
    assert by_rule(item(occurred_at=T0 - timedelta(days=8)), T0).rule == "archive"
    assert by_rule(item(), T0) is None


def test_verdict_strict_json():
    v = parse_verdict("```json\n" + OK_VERDICT + "\n```")
    assert (v.reaction, v.needs_reply, v.confidence) == ("reply_needed", True, 0.8)
    long = parse_verdict(json.dumps({"reaction": "assign", "summary": "x" * 900,
                                     "task": {"title": "T", "project": "vera", "type": "ops"},
                                     "confidence": "7"}))
    assert len(long.summary) == 300 and long.task["title"] == "T" and long.confidence == 1.0
    for bad in ("not json", "[]", json.dumps({"reaction": "delete_everything"})):
        with pytest.raises(BadVerdict):
            parse_verdict(bad)


def test_prompt_stable_part_first_with_owner_rules():
    rules = OwnerRules(text="Правило владельца X", version="2", origin="prefs")
    p1 = build_prompt(rules, item(), {"thread": [{"author": "A", "at": "t", "text": "раз"}]})
    p2 = build_prompt(rules, item(id=8, source="gmail"), None)
    assert p1.stable == p2.stable and "Правило владельца X" in p1.stable
    assert "раз" in p1.variable and json.loads(p2.variable)["context_degraded"] is True
    assert p1.messages()[0] == {"role": "system", "content": p1.stable}


def test_sla_measured_from_receipt():
    clock = Clock(T0 + timedelta(seconds=59))
    trace = Trace(received_at=T0, clock=clock)
    assert SLA_MS == 60_000
    assert trace.elapsed_ms() == 59_000 and trace.left_s(SLA_MS) == 1.0
    assert sla_state(60_000, None) == "in_time" and sla_state(60_001, None) == "late"
    assert sla_state(40_000, None) == "in_time"  # прежние 30 с больше не срыв
    assert sla_state(100, "breach_queue") == "breach_queue"


@pytest.mark.asyncio
async def test_sla_counts_delay_before_pickup():
    clock = Clock(T0 + timedelta(seconds=54))
    queue = FakeQueue(ok_result())
    d = await decide(item(), ports(queue, clock), idem_prefix="d1")
    assert d.decision_ms == 54_000 and d.received_at == T0 and d.sla_state == "in_time"
    assert queue.calls[0][1] == pytest.approx(3.0)  # до отметки 57 с от получения осталось 3 с
    late = await decide(item(), ports(FakeQueue(ok_result()), Clock(T0 + timedelta(seconds=61))),
                        idem_prefix="d1")
    assert late.sla_state == "breach_model" and late.decided_by == "rule:model_unavailable"


@pytest.mark.asyncio
async def test_decision_through_queue_records_steps():
    clock = Clock(T0 + timedelta(milliseconds=200))
    context = FakeContext(clock, cost_ms=400)
    queue = FakeQueue(ok_result())
    d = await decide(item(), ports(queue, clock, context), idem_prefix="d1")
    assert (d.reaction, d.sla_state, d.decided_by) == ("reply_needed", "in_time",
                                                       "queue:agent.office@3/2")
    assert context.calls == [1600]
    assert [s["step"] for s in d.steps] == ["picked", "rule", "owner_rules", "context", "model", "decided"]
    assert [a["model"] for a in d.attempts] == ["m1", "m2"]
    assert queue.calls[0][2] == "d1-7"
    assert all(SECRET_TEXT not in json.dumps(s) for s in d.steps)


@pytest.mark.asyncio
async def test_known_project_loads_one_profile_and_one_model_pass():
    profiles = []

    async def profile(project):
        profiles.append(project)
        return "Правило Veranda" if project == "veranda" else "Правило SIM"

    queue = FakeQueue(ok_result(json.dumps({**json.loads(OK_VERDICT), "project": "sim"})))
    runtime = replace(ports(queue, Clock(T0)), project_rules=profile)
    result = await decide(item(), runtime, idem_prefix="d1", project=" Veranda ")

    assert result.project == "veranda"
    assert profiles == ["veranda"]
    assert len(queue.calls) == 1
    prompt = queue.calls[0][0][0]["content"]
    assert "Правило Veranda" in prompt and "Правило SIM" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("review_project", "expected", "served_model"), [
    ("veranda", "no_action", "reported-by-review"),
    ("veranda", "no_action", None),
    ("sim", "needs_owner", "reported-by-review"),
])
async def test_discovered_project_is_evaluated_with_its_rules_before_issuing_work(review_project, expected, served_model):
    initial = replace(ok_result(json.dumps({**json.loads(OK_VERDICT), "project": "Veranda"})),
                      served_model="reported-by-first-pass", usage={"job_id": 501, "tokens_in": 20})
    reviewed = replace(ok_result(json.dumps({"reaction": "no_action", "project": review_project})),
                       served_model=served_model, usage={"job_id": 502, "tokens_in": 30})
    queue = FakeQueue(initial)
    original = queue.ask

    async def ask(*args):
        if queue.calls:
            queue.result = reviewed
        return await original(*args)

    queue.ask = ask
    profiles = []

    async def profile(project):
        profiles.append(project)
        return "Обычные уведомления сохранять без действий"

    runtime = replace(ports(queue, Clock(T0)), project_rules=profile)
    result = await decide(item(), runtime, idem_prefix="d1", project="other")

    assert (result.reaction, result.project) == (expected, "veranda")
    assert not result.project_confirmed
    assert result.served_model == served_model
    assert profiles == ["veranda"]
    assert [call[2] for call in queue.calls] == ["d1-7", "d1-7-project-veranda"]
    assert [entry["job_id"] for entry in result.usage] == [501, 502]
    assert "Обычные уведомления" not in queue.calls[0][0][0]["content"]
    assert "Обычные уведомления" in queue.calls[1][0][0]["content"]


@pytest.mark.asyncio
async def test_project_guidance_is_scoped_to_the_confirmed_text_card():
    queue = FakeQueue(ok_result())
    runtime = ports(queue, Clock(T0))
    for project in ("IT STEP", "vera"):
        await decide(item(), runtime, project=project, idem_prefix=project)
    work, other = [call[0][0]["content"] for call in queue.calls]
    assert "даты и числа" in work and "только в Jira" in work
    assert "даты и числа" not in other and "только в Jira" not in other
    assert "Рабочие сообщения по SinOS и IT STEP" not in other
    custom = "Запоминай только даты открытия набора."
    queue.result = ok_result(json.dumps({"reaction": "assign", "project": "itstep"}))
    runtime = replace(runtime, project_rules=AsyncMock(return_value=custom))
    result = await decide(item(), runtime, project="IT STEP", idem_prefix="edited")
    edited = queue.calls[-1][0][0]["content"]
    assert custom in edited and "даты и числа" not in edited
    assert _route(result)["route"] == "work"


@pytest.mark.asyncio
async def test_itstep_model_guess_after_timeout_never_masquerades_as_work_delivery():
    clock = Clock(T0)
    queue = FakeQueue(ok_result(json.dumps({"reaction": "assign", "project": "itstep"})))

    async def profile(project):
        assert project == "itstep"
        clock.at += timedelta(seconds=58)
        return "Рабочие поручения ведутся в Jira"

    runtime = replace(ports(queue, clock), project_rules=profile)
    result = await decide(item(), runtime, idem_prefix="d1")
    routed = _route(result)
    assert result.reaction == "needs_owner"
    assert not result.project_confirmed
    assert routed["route"] == "memory" and routed["review"] is True
    assert len(queue.calls) == 1


@pytest.mark.asyncio
async def test_itstep_suggestion_asks_for_review_but_source_metadata_keeps_work_area():
    queue = FakeQueue(ok_result(json.dumps({"reaction": "assign", "project": "itstep"})))
    runtime = ports(queue, Clock(T0))
    guessed = await decide(item(), runtime, idem_prefix="inferred")
    established = await decide(item(), runtime, idem_prefix="trusted", project="IT STEP")

    assert _route(guessed)["route"] == "memory"
    assert _route(guessed)["review"] is True
    assert _route(established)["route"] == "work"


@pytest.mark.asyncio
async def test_rule_decision_skips_model():
    queue = FakeQueue(ok_result())
    d = await decide(item(source_kind="transaction", source_ref="tx-1"), ports(queue, Clock(T0)),
                     idem_prefix="d1")
    assert (d.reaction, d.decided_by, d.sla_state) == ("to_finance", "rule:transaction", "in_time")
    assert queue.calls == []


@pytest.mark.parametrize(("outcome", "breach"), [
    ("refused_policy", "breach_queue"), ("refused_budget", "breach_queue"),
    ("queue_absent", "breach_queue"), ("timeout", "breach_model"), ("error", "breach_model")])
@pytest.mark.asyncio
async def test_failed_queue_falls_back_to_rule(outcome, breach):
    queue = FakeQueue(QueueResult(outcome, 50, error_kind="x"))
    d = await decide(item(), ports(queue, Clock(T0)), idem_prefix="d1")
    assert (d.reaction, d.sla_state, d.decided_by) == ("needs_owner", breach, "rule:model_unavailable")
    assert len(queue.calls) == 1


@pytest.mark.asyncio
async def test_bad_model_json_is_breach_model():
    d = await decide(item(), ports(FakeQueue(ok_result("oops")), Clock(T0)), idem_prefix="s")
    assert d.sla_state == "breach_model" and d.steps[-2]["detail"] == "bad_json:not json"


def test_schema_admits_only_known_reactions():
    """On 24.12.2026 a free model answered "news" and the same input was asked again for an hour."""
    schema = RESPONSE_FORMAT["json_schema"]["schema"]
    assert schema["properties"]["reaction"]["enum"] == list(REACTIONS)
    assert schema["required"] == ["reaction", "confidence"]
    # Everything that the prompt asks for is declared: a constrained model writes only declared fields.
    assert set(json.loads(OK_VERDICT)) < set(schema["properties"])
    assert {"project", "question", "result", "needs_executor"} < set(schema["properties"])
    with pytest.raises(BadVerdict):
        parse_verdict(json.dumps({"reaction": "news", "confidence": 1}))


def test_pm_queue_loads_without_console_secrets():
    """The dispatcher hands work to the PM, but its container has no console secrets."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("TOKEN_SECRET", "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID")}
    code = ("import sys, server_dispatcher.live; from dashboard.console import office_pm; "
            "sys.exit('dashboard.auth' in sys.modules)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env={**env, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    assert done.returncode == 0, done.stderr[-800:]


def test_classify_refusal():
    assert classify_refusal(403, '{"error":"model_not_allowed"}') == ("refused_policy", "policy")
    assert classify_refusal(429, '{"error":"request_cap_exhausted"}') == ("refused_budget", "budget")
    assert classify_refusal(None, "job 5 failed: daily budget cap reached") == ("refused_budget", "budget")
    assert classify_refusal(404, "unknown route queue 'x'") == ("queue_absent", "queue_absent")
    assert classify_refusal(None, "route queue q: no step answered within 8700 ms")[0] == "timeout"
    assert classify_refusal(500, "boom") == ("error", "http_500")
    assert classify_refusal(400, "token budget exceeded for model")[0] == "error"
    assert classify_refusal(429, '{"error": "rate_limited", "note": "budget"}')[0] == "error"


def _handler(responses: list[httpx.Response], seen: list[httpx.Request], key: str | None = None):
    """Поддельный Брокер: при заданном key отвечает 401 на любой запрос без ключа проекта."""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if key is not None and request.headers.get("X-Project-Key") != key:
            return httpx.Response(401, json={"detail": "missing project key"})
        return responses.pop(0)
    return httpx.MockTransport(handler)


def _broker(responses: list[httpx.Response], seen: list[httpx.Request]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=_handler(responses, seen))


def _keyed(responses: list[httpx.Response], seen: list[httpx.Request], key: str = "k") -> httpx.AsyncClient:
    return broker_http(key, transport=_handler(responses, seen, key))


@pytest.mark.parametrize(("status", "body", "outcome"), [
    (403, {"error": "model_not_allowed"}, "refused_policy"),
    (429, {"error": "request_cap_exhausted", "message": "lifetime allowance"}, "refused_budget")])
@pytest.mark.asyncio
async def test_policy_or_budget_refusal_is_never_retried_elsewhere(sqlite_db, status, body, outcome):
    seen: list[httpx.Request] = []
    async with _keyed([httpx.Response(status, json=body)], seen) as http:
        result = await QueueClient(http, "http://broker").ask(_agent_input(), 5.0, "d1-1")
    assert result.outcome == outcome and result.refused
    assert len(seen) == 1
    assert seen[0].url.params.get("queue") == "agent.office"
    assert "capability" not in seen[0].url.params
    assert seen[0].headers["Idempotency-Key"] == "d1-1"


@pytest.mark.asyncio
async def test_budget_refusal_from_job_is_final(sqlite_db):
    seen: list[httpx.Request] = []
    responses = [httpx.Response(202, json={"job_id": 9, "status": "pending"}),
                 httpx.Response(200, json={"status": "error", "error": "daily budget cap reached"})]
    async with _keyed(responses, seen) as http:
        result = await QueueClient(http, "http://broker").ask(_agent_input(), 5.0, "d1-1")
    assert result.outcome == "refused_budget"
    assert [r.method for r in seen] == ["POST", "GET"]


@pytest.mark.asyncio
async def test_broker_key_on_submit_and_poll(sqlite_db):
    from vera_shared.llm.agent_registry import save_prompt
    await save_prompt("dispatcher", "Проверь источник входящего", 0)
    seen: list[httpx.Request] = []
    route = {"queue": "agent.office", "version": 1, "steps": [{"model": "m"}]}
    responses = [httpx.Response(202, json={"job_id": 9, "status": "pending"}),
                 httpx.Response(200, json={"status": "done", "text": OK_VERDICT, "route": route})]
    async with _keyed(responses, seen, key="broker-key") as http:
        result = await QueueClient(http, "http://broker").ask(_agent_input(), 5.0, "d1-1")
    import json
    payload = json.loads(seen[0].content)
    assert payload["labels"]["agent"] == "dispatcher" and payload["labels"]["prompt_version"] == "1"
    assert payload["labels"]["employee"] == "secretary"
    assert payload["messages"][0]["content"].endswith("\n\nПроверь источник входящего")
    assert payload["messages"][1]["content"] == "inbox event"
    assert payload["response_format"] == RESPONSE_FORMAT
    assert payload["max_tokens"] >= RESULT_CHARS  # a ready result of the full length is never cut
    assert result.outcome == "ok" and result.route["version"] == 1 and result.text == OK_VERDICT
    assert [(r.method, r.headers["X-Project-Key"]) for r in seen] == [
        ("POST", "broker-key"), ("GET", "broker-key")]


@pytest.mark.parametrize("served_model", [None, "gpt-6.1-terra-2026-12-01"])
@pytest.mark.asyncio
async def test_job_selection_survives_missing_route_without_inventing_a_step(sqlite_db, served_model):
    responses = [
        httpx.Response(202, json={"job_id": 9, "status": "pending"}),
        httpx.Response(200, json={"status": "done", "text": OK_VERDICT, "provider": "codex-sub",
                                  "model": "codex-sub/gpt-6.1-terra", "model_served": served_model}),
    ]
    async with _keyed(responses, []) as http:
        result = await QueueClient(http, "http://broker").ask(_agent_input(), 5.0, "live-7")
    decision = await decide(item(), ports(FakeQueue(result), Clock(T0)), idem_prefix="live")
    assert decision.decided_by == "queue:agent.office@?/?"
    assert decision.served_model == served_model
    assert len(decision.attempts) == 1
    assert decision.attempts[0]["model"] == "codex-sub/gpt-6.1-terra"
    assert decision.attempts[0]["provider"] == "codex-sub"
    assert decision.attempts[0]["step"] is None


@pytest.mark.asyncio
async def test_broker_without_key_is_an_error_not_a_decision(sqlite_db):
    async with httpx.AsyncClient(transport=_handler([], [], key="k")) as keyless:
        result = await QueueClient(keyless, "http://broker").ask(_agent_input(), 5.0, "d1-1")
    assert (result.outcome, result.error_kind) == ("error", "http_401")


@pytest.mark.parametrize("responses", [
    [httpx.Response(202, text="<html>proxy</html>")],
    [httpx.Response(202, json=["not", "an", "object"])],
    [httpx.Response(202, json={"status": "pending"})],
    [httpx.Response(202, json={"job_id": 9}), httpx.Response(200, text="not json")],
])
@pytest.mark.asyncio
async def test_broker_bad_response_is_queue_error(sqlite_db, responses):
    async with _keyed(list(responses), []) as http:
        result = await QueueClient(http, "http://broker").ask(_agent_input(), 2.0, "d1-1")
    assert (result.outcome, result.error_kind) == ("error", "bad_response")


@pytest.mark.asyncio
async def test_context_client_deadline_and_errors():
    seen: list[httpx.Request] = []
    responses = [httpx.Response(200, json={"thread": [], "degraded": True}), httpx.Response(500),
                 httpx.Response(200, text="<html>"), httpx.Response(200, json={"thread": "x"}),
                 httpx.Response(200, json=[1])]
    async with _broker(responses, seen) as http:
        client = ContextClient(http, "http://search/", "s3cret")
        first = await client.event(5, 9000)
        rest = [await client.event(5, 300) for _ in range(4)]
    assert first.outcome == "degraded"
    assert rest == [ContextResult(None, "error")] * 4
    assert json.loads(seen[0].content)["budget_ms"] == 1500
    assert seen[0].headers["X-Internal-Secret"] == "s3cret"
    assert "X-Project-Key" not in seen[0].headers


@pytest.mark.asyncio
async def test_no_secrets_or_contents_in_logs(sqlite_db, caplog):
    caplog.set_level(logging.DEBUG)
    async with _broker([httpx.Response(500, text=SECRET_TEXT)], []) as http:
        await ContextClient(http, "http://search", "s3cret-key").event(5, 1000)
    async with _keyed([httpx.Response(403, json={"error": SECRET_TEXT})], [], key="broker-key-123") as http:
        result = await QueueClient(http, "http://broker").ask(
            _agent_input(SECRET_TEXT), 5.0, "d1-1")
    assert result.error_kind == "policy"
    for needle in (SECRET_TEXT, "s3cret-key", "broker-key-123"):
        assert needle not in caplog.text
        assert needle not in repr(result)


@pytest.mark.asyncio
async def test_no_text_goes_to_owner_without_model():
    class Empty(FakeContext):
        async def event(self, event_id, budget_ms):
            return ContextResult({"thread": [{"text": "  "}], "degraded": False}, "ok")

    queue = FakeQueue(ok_result())
    d = await decide(item(), ports(queue, Clock(T0), Empty()), idem_prefix="s")
    assert (d.reaction, d.decided_by, d.sla_state) == ("needs_owner", "rule:no_text", "in_time")
    assert queue.calls == []
    with_summary = await decide(item(summary="Счёт на оплату"), ports(queue, Clock(T0), Empty()),
                                idem_prefix="s")
    assert with_summary.reaction == "reply_needed"
    assert "Счёт на оплату" in queue.calls[0][0][1]["content"]


def test_default_rules_match_live_dispatcher():
    from dashboard.console.inbox import dispatch
    assert DEFAULT_RULES == dispatch.DEFAULT_RULES


@pytest.mark.asyncio
async def test_owner_rules_change_without_redeploy(sqlite_db, monkeypatch):
    monkeypatch.delenv("INBOX_OWNER_RULES", raising=False)
    assert (await load_owner_rules()).text == DEFAULT_RULES
    monkeypatch.setenv("INBOX_OWNER_RULES", "Из окружения")
    assert (await load_owner_rules()).origin == "env"
    async with sqlite_db() as s:
        s.add(ConsolePrefRow(key=PREFS_KEY, value={"text": "Ключ T1", "version": 4}))
        await s.commit()
    rules = await load_owner_rules()
    assert (rules.text, rules.version, rules.origin) == ("Ключ T1", "4", "prefs")
    async with sqlite_db() as s:
        s.add(ConsoleStudioItemRow(kind="inbox", id="rules", body={"text": "С экрана"}))
        await s.commit()
    assert (await load_owner_rules()).text == "С экрана"


def _agent_input(text="inbox event"):
    from vera_shared.inbox.dispatch_core.prompt import GOAL
    return [{"role": "system", "content": GOAL}, {"role": "user", "content": text}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("context", "outcome"), [
    (None, "timeout"), (None, "error"), ({"thread": [], "degraded": True}, "degraded")])
async def test_a_failed_context_is_not_an_empty_input(context, outcome):
    class Failed(FakeContext):
        async def event(self, event_id, budget_ms):
            return ContextResult(context, outcome)

    queue = FakeQueue(ok_result())
    d = await decide(item(), ports(queue, Clock(T0), Failed()), idem_prefix="s")
    assert (d.reaction, d.decided_by, d.sla_state) == ("needs_owner", "rule:context_unavailable", "breach_model")
    assert queue.calls == []
    assert [s["detail"] for s in d.steps if s["step"] in ("context", "model")] == [outcome, "no_context"]
    known = await decide(item(summary="Счёт на оплату"), ports(queue, Clock(T0), Failed()), idem_prefix="s")
    assert known.reaction == "reply_needed"
