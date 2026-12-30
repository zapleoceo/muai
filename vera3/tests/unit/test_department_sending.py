"""Send recovery and server roles against a Broker that keeps idempotency keys. Only HTTP is replaced."""
from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.department import (
    api,
    role_worker,
    roles,
    sending,
    store,
    worker,
)
from dashboard.console.studio_team import state as st
from studio_kit import FakeBroker, install_staff
from vera_shared.llm.agent_registry import TEMPLATES, save_prompt
from vera_shared.llm.employee_roles import READER_RULES

pytestmark = pytest.mark.asyncio
DUTY = {"title": "Проверка", "prompt": "Сделай отчёт", "priority": 100, "rev": 0,
        "source": "office", "kind": "blocked", "enabled": True, "agent": "staff-iris"}
EVENT = {"source": "office", "kind": "blocked", "external_id": "e1", "payload": {}}
USAGE = {"tokens_in": 100, "tokens_out": 10, "cost_usd": 0.5, "provider": "claude-sub", "model_served": "sonnet"}


class Crash(BaseException):
    """The process dies: no handler of the engine may run."""


class Broker:
    """`fail` is raised instead of the next replies; with `lost` the job is created first."""

    def __init__(self) -> None:
        self.jobs: dict[int, dict] = {}
        self.keys: dict[str, int] = {}
        self.posts: list[tuple[str, dict, dict]] = []
        self.fail: list[BaseException] = []
        self.lost = False
        self.ready: bool | Exception = True
        self.subscription = True
        self.no_paid: object = True
        self.models: list[dict] | Exception = [{"id": "sonnet", "owned_by": "claude-sub"}]
        self.status: dict = {}
        self.text = json.dumps({"answer": "Готово"})

    async def request(self, path, *, post=None, key=None, **params):
        if path == "jobs":
            self.posts.append((key, copy.deepcopy(post), params))
            if self.fail and not self.lost:
                raise self.fail.pop(0)
            if key not in self.keys:
                self.keys[key] = len(self.jobs) + 1
                self.jobs[self.keys[key]] = {"job_id": self.keys[key], "status": "done", "text": self.text, **USAGE,
                                             "labels": post["labels"], "trace_id": post["trace_id"], **self.status}
            if self.fail:
                raise self.fail.pop(0)
            return {"job_id": self.keys[key]}
        if path.startswith("queues/"):
            assert params == ({"require_subscription": "true", "no_paid": "true"} if self.subscription else {})
            if isinstance(self.ready, Exception):
                raise self.ready
            return {"queue": path.split("/")[1], "ready": self.ready, "no_paid": self.no_paid}
        if path == "models":
            if isinstance(self.models, Exception):
                raise self.models
            return {"data": self.models}
        if self.fail:
            raise self.fail.pop(0)
        if int(path.split("/")[1]) not in self.jobs:
            raise studio_broker.BrokerError(404, "нет", status=404)
        return self.jobs[int(path.split("/")[1])]


def refusal(status, job=None):
    return studio_broker.BrokerError(status if status in (404, 409, 429) else 502, "отказ", status=status,
                                     existing_job_id=job)


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    monkeypatch.setattr(roles, "ROLES", {})
    await install_staff()
    fake = Broker()
    monkeypatch.setattr(studio_broker, "request", fake.request)
    monkeypatch.setattr(studio_broker, "resolve_model", FakeBroker().resolve_model)
    return fake


async def tick(times: int = 1, *, wait: bool = False) -> None:
    for _ in range(times):
        if wait:
            for row in await store.rows(states=worker.ACTIVE):
                old = (datetime.now(UTC) - timedelta(minutes=4)).isoformat()
                await store.save({**row, "at": old, "due": old if row.get("due") else None})
        await worker.tick(schedule=False)


async def agent_event() -> st.Row:
    await api.save_duty("duty", api.Duty(**DUTY))
    return await api.receive(api.Incoming(**EVENT))


async def test_reader_rules_reach_saved_studio_employee_without_changing_event(broker) -> None:
    await save_prompt("studio", "Авторские правила", 0)
    await agent_event()
    await tick()
    [(_, body, _)] = broker.posts
    first, *rest = body["messages"]
    assert first == {"role": "system", "content": first["content"]}
    assert first["content"].endswith("Авторские правила\n\n" + READER_RULES)
    assert "AI латиницей" in first["content"] and "refs, href и API" in first["content"]
    assert all(READER_RULES not in m["content"] for m in rest)
    assert body["labels"]["agent"] == DUTY["agent"]
    assert body["labels"]["prompt_version"] == "1"
    assert rest[-1]["role"] == "user" and DUTY["prompt"] in rest[-1]["content"]


async def crash_after_post(broker) -> st.Row:
    """The Broker has the job, the server died before it read the number."""
    event = await agent_event()
    broker.lost, broker.fail = True, [Crash()]
    with pytest.raises(Crash):
        await tick()
    broker.lost = False
    assert (await store.require(event["id"]))["state"] == "sending"
    return event


async def test_restart_finds_the_same_job_with_the_saved_request(broker):
    event = await crash_after_post(broker)
    await save_prompt("studio", "Другая инструкция", 0)  # a request built now would differ
    await tick()
    assert len(broker.posts) == 1  # the sender may still be alive
    await tick(2, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "done" and row["answer"] == "Готово" and row["jobs"] == [1]
    assert broker.posts[0] == broker.posts[1] and len(broker.posts) == 2 and len(broker.jobs) == 1
    attempt = (await st.rows("attempt"))[0]
    assert attempt["status"] == "accepted" and attempt["job_id"] == 1


async def test_lost_reply_is_recovered_without_a_restart(broker):
    event = await agent_event()
    broker.lost, broker.fail = True, [studio_broker.BrokerError(502, "нет ответа")]
    await tick()
    row = await store.require(event["id"])
    assert row["state"] == "sending" and row["trace"][-1]["message"] == sending.UNANSWERED
    await tick()
    assert len(broker.posts) == 1  # not before the pause ends
    broker.fail = [refusal(503)]
    await tick(3, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "done" and len(broker.jobs) == 1
    assert [s["message"] for s in row["trace"]].count(sending.UNANSWERED) == 1


async def test_nothing_was_sent_so_the_turn_starts_again(broker, monkeypatch):
    event = await agent_event()

    async def dies(*_a, **_k):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(studio_broker, "resolve_model", dies)
        with pytest.raises(Crash):
            await tick()
    await tick(3, wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.posts) == 1


async def test_conflict_joins_only_our_job(broker):
    event = await crash_after_post(broker)
    broker.fail = [refusal(409, job=1)]
    await tick(2, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "done" and row["jobs"] == [1]


@pytest.mark.parametrize("case", ["no_id", "foreign", "gone", "expired", "refused"])
async def test_unverifiable_job_waits_for_a_check(broker, case):
    event = await crash_after_post(broker)
    if case == "foreign":
        broker.jobs[1]["trace_id"] = "another"
    if case == "expired":
        call = await store.last_call(event["id"])
        await store.save_call({**call, "sent_at": call["sent_at"] - timedelta(days=6, minutes=1)})
    else:
        broker.fail = [refusal(422) if case == "refused" else
                       refusal(409, {"no_id": None, "foreign": 1, "gone": 9}[case])]
    sent = len(broker.posts)
    await tick(3, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "failed" and "верьте" in row["error"] and row["jobs"] == []
    assert (await store.last_call(event["id"]))["state"] == sending.UNCONFIRMED
    assert len(broker.posts) == sent + (case != "expired") and len(broker.jobs) == 1


async def test_definite_quota_refusal_waits_then_repeats(broker):
    event = await agent_event()
    broker.fail = [refusal(429)]
    await tick(2)
    row = await store.require(event["id"])
    assert row["state"] == "queued" and row["due"] and not row.get("error") and len(broker.posts) == 1
    await tick(2, wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.jobs) == 1


async def test_spend_is_kept_in_the_event_and_the_turn(broker):
    event = await agent_event()
    await tick(3)
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    # The cache of this Claude answer was not reported, so its input is a lower bound.
    assert row["spend"] == {"turns": 1, "tokens_in": 100, "tokens_out": 10, "cost_usd": 0.5, "input_min": 1}
    assert (call["state"], call["job_id"], call["tokens_in"], call["model_served"]) == ("done", 1, 100, "sonnet")


@pytest.mark.parametrize(("reported", "whole", "short"), [
    ({"cache_read_tokens": 80}, 180, True),
    ({"cache_read_tokens": 80, "cache_write_tokens": 5, "cache_in_input": False}, 185, False),
    ({"cache_read_tokens": 80, "provider": "codex-sub", "cache_in_input": True}, 100, False),
    ({"cache_read_tokens": 780, "cache_in_input": None, "billing_type": "subscription"}, 780, True),
])
async def test_the_spend_counts_the_whole_input(broker, reported, whole, short):
    broker.status = reported
    event = await agent_event()
    await tick(3)
    row, call = await store.require(event["id"]), await store.last_call(event["id"])
    assert row["spend"]["tokens_in"] == call["tokens_in"] == whole and ("input_min" in row["spend"]) is short


@pytest.mark.parametrize(("body", "job"), [
    ({"detail": {"error": "idempotency_key_conflict", "existing_job_id": 7}}, 7),
    ({"detail": {"error": "idempotency_key_conflict"}}, None), ({"detail": "x"}, None), ([], None)])
async def test_conflict_body(body, job):
    import httpx
    assert studio_broker._existing_job(httpx.Response(409, json=body)) == job


# Server roles

class Role:
    def __init__(self) -> None:
        self.prepared: list[dict] = []
        self.applied: list[dict] = []
        self.outcomes: list = []
        self.enabled = True
        self.request = roles.Request([{"role": "system", "content": "Правила"}, {"role": "user", "content": "Данные"}],
                                     {"temperature": 0.1}, {"seen": 1})
        roles.register(roles.Role("pm", "PM", "agent.office.pm", self.prepare, self.apply, lambda: self.enabled))

    async def prepare(self, row):
        self.prepared.append(row)
        return self.request

    async def apply(self, row, answer):
        self.applied.append({**row, "answer": answer})
        outcome = self.outcomes.pop(0) if self.outcomes else roles.Done(answer.text)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def role(broker):
    return Role()


async def add(key="t1", **options):
    return await roles.enqueue("pm", "office", "brief", key, {"task_id": key, "room": "main"}, **options)


async def test_role_turn_goes_to_its_queue_and_finishes(broker, role):
    await save_prompt("pm", "Правленая инструкция", 0)
    event = await add()
    await tick(2)
    row = await store.require(event["id"])
    assert row["state"] == "done" and row["answer"] == broker.text and row["spend"]["turns"] == 1
    _, body, params = broker.posts[0]
    assert params == {"queue": "agent.office.pm"} and body["temperature"] == 0.1
    assert body["workflow"] == "office.pm" and body["labels"]["agent"] == "pm"
    assert body["messages"] == [{"role": "system", "content": body["messages"][0]["content"]},
                                {"role": "user", "content": "Данные"}]
    assert role.applied[0]["memo"] == {"seen": 1} and role.applied[0]["answer"].job["provider"] == "claude-sub"
    assert "memo" not in (await api.department())["events"][0]


async def test_only_the_engine_adds_the_instruction(broker, role):
    await save_prompt("pm", "Правленая инструкция", 0)
    ticket = "t"
    row = {"priority": "batch"}
    body = await role_worker.payload(roles.ROLES["pm"], row, role.request, ticket)
    text = body["messages"][0]["content"]
    assert text.count("Правленая инструкция") == 1 and text.endswith("\nПравила") and TEMPLATES["pm"] not in text
    bare = roles.Request([{"role": "user", "content": "Данные"}])
    body = await role_worker.payload(roles.ROLES["pm"], row, bare, ticket)
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    twice = roles.Request([{"role": "system", "content": TEMPLATES["pm"] + "\nПравила"}, role.request.messages[1]])
    with pytest.raises(ValueError, match="instruction"):
        await role_worker.payload(roles.ROLES["pm"], row, twice, ticket)


async def test_urgent_then_older_events_go_first(broker, role):
    for key, rank in (("usual", 2), ("urgent", 0), ("usual-later", 2), ("soon", 1)):
        await add(key, rank=rank)
    await tick()
    assert [r["external_id"] for r in role.prepared] == ["urgent", "soon", "usual", "usual-later"]


async def test_failed_effect_rolls_back_and_applies_the_kept_answer_again(broker, role):
    async def busy():
        await st.put("probe", "p", {"at": st.clock()})
        raise RuntimeError("исполнителя заняли")

    async def saved():
        await st.put("probe", "p", {"at": st.clock(), "ok": True})

    role.outcomes = [roles.Done("ТЗ", busy), roles.Done("ТЗ", saved)]
    event = await add()
    await tick(2)
    row = await store.require(event["id"])
    assert row["state"] == "running" and row["failures"] == 1 and "RuntimeError" in row["error"]
    assert await st.find("probe", "p") is None and row["due"] > st.clock()
    broker.jobs.clear()  # the reply is ours already
    await tick(wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "done" and "error" not in row and row["failures"] == 0
    assert (await st.find("probe", "p"))["ok"] and len(broker.posts) == 1 and len(role.prepared) == 1


async def test_constant_failure_stays_visible_with_a_growing_pause(broker, role):
    role.outcomes = [ValueError("x") for _ in range(9)]
    event = await add()
    await tick()
    await tick(5, wait=True)
    row = await store.require(event["id"])
    assert row["failures"] == 5 and "ValueError" in row["error"] and len(broker.posts) == 1
    assert datetime.fromisoformat(row["due"]) - datetime.now(UTC) > timedelta(minutes=3)
    assert [s["message"] for s in row["trace"]].count(row["error"]) == 1
    shown = (await api.department())["events"][0]
    assert shown["failures"] == 5 and shown["error"] == row["error"]


async def test_again_with_memo_is_the_next_turn(broker, role):
    role.request = roles.Request(role.request.messages)
    role.outcomes = [roles.Again("Часть 1 из 3", {"part": 1}), roles.Again("Часть 2 из 3", {"part": 2})]
    event = await add()
    await tick(6)
    row = await store.require(event["id"])
    assert row["state"] == "done" and row["failures"] == 0 and "error" not in row
    assert [r.get("memo") for r in role.prepared] == [None, {"part": 1}, {"part": 2}]
    assert len({key for key, *_ in broker.posts}) == 3
    assert row["spend"] == {"turns": 3, "tokens_in": 300, "tokens_out": 30, "cost_usd": 1.5, "input_min": 1}


async def test_again_replaces_the_memo_only_when_it_is_given(broker, role):
    role.request = roles.Request(role.request.messages)
    role.outcomes = [roles.Again("Часть", {"part": 1}), roles.Again("Не JSON"), roles.Again("Заново", {})]
    await add()
    await tick(9, wait=True)
    assert [r.get("memo") for r in role.prepared] == [None, {"part": 1}, {"part": 1}, {}]
    assert [r.get("failures", 0) for r in role.prepared] == [0, 0, 1, 0]


async def test_again_without_memo_counts_as_a_failure(broker, role):
    role.outcomes = [roles.Again("Ответ не JSON")]
    event = await add()
    await tick(3)
    row = await store.require(event["id"])
    assert row["state"] == "queued" and row["failures"] == 1 and row["error"] == "Ответ не JSON"
    await tick(2, wait=True)
    assert role.prepared[1]["correction"] == "Ответ не JSON"
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.posts) == 2


async def test_wait_keeps_the_answer(broker, role):
    role.outcomes = [roles.Wait("Нет исполнителя", 30)]
    event = await add()
    await tick(3)
    assert (await store.require(event["id"]))["state"] == "running" and len(role.applied) == 1
    await tick(wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.posts) == 1


async def test_broker_error_starts_a_new_turn_after_a_pause(broker, role):
    event = await add()
    await tick()
    broker.jobs[1].update(status="error", error_code="cli_error")
    await tick()
    row = await store.require(event["id"])
    assert row["state"] == "queued" and "cli_error" in row["error"] and not role.applied
    await tick(2, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "done" and row["jobs"] == [1, 2] and row["spend"]["turns"] == 2


@pytest.mark.parametrize("answer", [None, False, "true"])
async def test_nothing_is_sent_until_the_broker_confirms_the_ban_on_paid_keys(broker, role, answer):
    broker.no_paid = answer
    event = await add()
    await tick(2)
    assert (await store.require(event["id"]))["state"] == "queued" and not broker.posts
    broker.no_paid = True
    await tick(2, wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and broker.posts[0][1]["no_paid"] is True


@pytest.mark.parametrize("ready", [False, refusal(503), refusal(404)])
async def test_role_waits_until_its_queue_is_ready(broker, role, ready):
    broker.ready = ready
    event = await add()
    await tick(2)
    row = await store.require(event["id"])
    assert row["state"] == "queued" and "не готова" in row["trace"][-1]["message"] and not broker.posts
    assert not row.get("failures")
    broker.ready = True
    await tick(2, wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.posts) == 1


@pytest.mark.parametrize(("status", "state"), [(400, "failed"), (422, "failed"), (429, "queued"), (403, "queued")])
async def test_refused_role_request_ends_only_when_it_is_invalid(broker, role, status, state):
    event = await add()
    broker.fail = [refusal(status)]
    await tick(2)
    row = await store.require(event["id"])
    assert row["state"] == state and "отказ" in row["error"] and len(broker.posts) == 1


async def test_unconfirmed_role_event_ends_visibly_without_a_new_post(broker, role):
    event = await add()
    broker.lost, broker.fail = True, [Crash()]
    with pytest.raises(Crash):
        await tick()
    broker.lost, broker.fail = False, [refusal(409)]
    await tick(4, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "failed" and "Сверьте" in row["error"] and len(broker.posts) == 2
    assert (await add())["state"] == "failed" and len(role.prepared) == 1


@pytest.mark.parametrize("change", [{"labels": {"source": "another"}}, {"job_id": 99}, None])
async def test_accepted_job_without_a_checkable_result_is_never_replaced(broker, role, change):
    event = await add()
    await tick()
    if change:
        broker.jobs[1].update(change)  # not provably ours
    else:
        broker.jobs.clear()  # already deleted by the Broker
    await tick(4, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "failed" and "№1" in row["error"] and row["jobs"] == [1]
    assert (await store.last_call(event["id"]))["state"] == sending.UNCONFIRMED
    assert len(broker.posts) == 1 and not role.applied


async def test_unreachable_result_is_asked_again_visibly(broker, role):
    event = await add()
    await tick()
    broker.fail = [refusal(502), refusal(403)]
    await tick(2, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "running" and "не отдаёт результат" in row["trace"][-1]["message"]
    await tick(wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.posts) == 1


async def test_broker_errors_are_repeated_a_few_times(broker, role):
    broker.status = {"status": "error", "error_code": "cli_failed"}
    event = await add()
    await tick(12, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "failed" and "cli_failed" in row["error"] and not role.applied
    assert len(broker.posts) == 1 + worker.REPAIRS == row["spend"]["turns"]


async def test_an_answer_ends_the_count_of_broker_errors(broker, role):
    role.outcomes = [roles.Again("Часть", {"part": n}) for n in range(3)]
    event = await add()
    for turn in range(8):
        broker.status = {"status": "error" if turn % 2 == 0 else "done"}
        await tick(2, wait=True)
    assert (await store.require(event["id"]))["state"] == "done" and len(broker.posts) == 8


async def test_job_cancelled_at_the_broker_is_not_repeated(broker, role):
    broker.status = {"status": "cancelled"}
    event = await add()
    await tick(4, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "cancelled" and row["error"] and len(broker.posts) == 1


@pytest.mark.parametrize("step", ["prepare", "apply"])
async def test_fail_ends_the_event_with_its_reason(broker, role, monkeypatch, step):
    written = []

    async def effect():
        written.append(1)

    async def fail(*_a):
        return roles.Fail("Нужен человек", effect)
    monkeypatch.setattr(roles, "ROLES", {"pm": replace(roles.ROLES["pm"], **{step: fail})})
    event = await add()
    await tick(5, wait=True)
    row = await store.require(event["id"])
    assert (row["state"], row["error"], row["due"]) == ("failed", "Нужен человек", None) and written == [1]
    assert len(broker.posts) == (step == "apply")


async def test_free_role_never_gets_a_paid_key(broker, role, monkeypatch):
    monkeypatch.setattr(roles, "ROLES", {"pm": replace(roles.ROLES["pm"], billing="free")})
    broker.subscription = False
    await add()
    await tick()
    assert broker.posts[0][1]["key_tier"] == "free" and "no_paid" not in broker.posts[0][1]


@pytest.mark.parametrize("billing", ["subscription", "free"])
@pytest.mark.parametrize("tier", ["paid", "auto"])
async def test_role_cannot_ask_for_a_paid_key(broker, role, billing, tier):
    request = roles.Request([{"role": "user", "content": "x"}], {"key_tier": tier})
    with pytest.raises(ValueError, match="paid"):
        await role_worker.payload(replace(roles.ROLES["pm"], billing=billing), {"priority": "batch"}, request, "t")


async def test_disabled_role_leaves_events_in_place(broker, role):
    role.enabled = False
    event = await add()
    await tick(2)
    assert (await store.require(event["id"]))["state"] == "queued" and not broker.posts
    role.enabled = True
    await tick()
    role.enabled = False
    await tick(2)
    assert (await store.require(event["id"]))["state"] == "running" and not role.applied


async def test_role_send_survives_a_restart(broker, role):
    event = await add()
    broker.lost, broker.fail = True, [Crash()]
    with pytest.raises(Crash):
        await tick()
    role.request = roles.Request([{"role": "user", "content": "Другое"}])
    await tick(2, wait=True)
    assert (await store.require(event["id"]))["state"] == "done"
    assert len(broker.jobs) == 1 and len(role.prepared) == 1 and broker.posts[0] == broker.posts[1]


async def test_intake_runs_every_tick_and_its_failure_is_contained(broker):
    calls = []

    async def intake():
        calls.append(1)
        raise RuntimeError

    base = Role()
    roles.ROLES.clear()
    roles.register(roles.Role("pm", "PM", "q", base.prepare, base.apply, intake=intake))
    await add()
    await tick(2)
    assert len(calls) == 2 and base.applied
