"""Live pulse, persisted evidence, and the automatic fallback boundary."""
import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard.console.inbox import jobs, rapid, worker
from dashboard.console.studio_team import state
from server_dispatcher import accounting, delivery_loop, live
from server_dispatcher.context_client import ContextResult
from server_dispatcher.decide import decide
from server_dispatcher.queue_client import QueueClient, broker_http
from test_server_dispatcher_core import (
    T0,
    Clock,
    FakeContext,
    FakeQueue,
    item,
    ok_result,
    ports,
)
from vera_shared.inbox import live_dispatcher
from vera_shared.llm.broker_errors import BrokerJobPending
from vera_shared.office.dispatcher_names import LEGACY_DISPATCHER
from vera_shared.office.task_intake import route_for


@pytest.fixture
def owner_control(monkeypatch):
    monkeypatch.setattr(live_dispatcher, "read_control", AsyncMock(return_value={}))
    monkeypatch.setattr(delivery_loop.server, "run_one", AsyncMock(return_value=False))


@pytest.mark.parametrize("mode,status,age,active", [
    ("off", "ok", 0, False), ("shadow", "ok", 0, False), ("live", "error", 0, False),
    ("live", "ok", -1, False), ("live", "ok", 60, True), ("live", "ok", 61, False),
])
def test_pulse_only_counts_fresh_successful_live_pass(mode, status, age, active):
    pulse = {"mode": mode, "status": status, "checked_at": T0.isoformat()}
    now = T0 + timedelta(seconds=age)
    assert live_dispatcher.is_fresh(pulse, now) is active


@pytest.mark.asyncio
async def test_pulse_checked_against_local_mode(sqlite_db, monkeypatch):
    monkeypatch.setattr(live_dispatcher, "utc_naive_now", lambda: T0)
    await state.put(live_dispatcher.KIND, live_dispatcher.KEY, {
        "mode": "live", "status": "ok", "checked_at": T0.isoformat(),
    })
    monkeypatch.setenv("DISPATCHER_MODE", "off")
    assert not await live_dispatcher.active()
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    assert await live_dispatcher.active()


@pytest.mark.asyncio
async def test_live_pulse_keeps_the_specialist_and_expiry_restores_primary(sqlite_db, monkeypatch):
    clock = Clock(T0)
    monkeypatch.setattr(live_dispatcher, "utc_naive_now", clock)
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    await state.put(live_dispatcher.KIND, live_dispatcher.KEY, {
        "mode": "live", "status": "ok", "checked_at": T0.isoformat(),
    })
    seen = []

    async def tick(*, specialists_only):
        seen.append(specialists_only)
        assert route_for().responsible == LEGACY_DISPATCHER
        if len(seen) == 2:
            raise asyncio.CancelledError
        clock.at += timedelta(seconds=61)
        return 0

    monkeypatch.setattr(worker, "tick", tick)
    with pytest.raises(asyncio.CancelledError):
        await worker._legacy()
    assert seen == [True, False]


@pytest.mark.asyncio
async def test_d1_pass_uses_the_leased_job_and_reports_actual_result(
    owner_control, monkeypatch, tmp_path, sqlite_db,
):
    stop = asyncio.Event()
    ticket = {"id": "501", "fence": "test"}
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(live.repo, "get", AsyncMock(return_value=item()))
    pending = [ticket]
    reserve = AsyncMock(side_effect=lambda _: pending.pop() if pending else None)
    monkeypatch.setattr(live.jobs, "reserve", reserve)
    answer = ok_result()
    answer.usage.update({"job_id": 321, "tokens_in": 76})
    queue = FakeQueue(answer)
    capture = AsyncMock()
    monkeypatch.setattr(accounting, "save_receipt", capture)

    async def put(kind, key, body):
        if body.get("last_item_id") == 7:
            stop.set()

    async def process(picked, *, agent, target_s):
        assert picked is ticket
        assert target_s == 30
        verdict = await agent({"id": 501, "project": "personal"}, 6)
        assert verdict["route"] == "memory" and verdict["outcome"] == "Просит счёт"
        assert verdict["_dispatcher"]["reaction"] == "reply_needed"
        assert verdict["_dispatcher"]["attempts"][-1]["model"] == "m2"
        return rapid.DispatcherReceipt(7, "ready", "test-card")

    writes = AsyncMock(side_effect=put)
    monkeypatch.setattr(live.studio, "put", writes)
    monkeypatch.setattr(live.rapid, "process_event", process)
    pulse_file = tmp_path / "pulse"
    async with asyncio.timeout(5):
        await live.run_live(ports(queue, Clock(T0)), stop, pulse_file)
    reserve.assert_awaited_with(jobs.INPUT)
    delivery_loop.server.run_one.assert_awaited_with(jobs.DELIVERY, server_dispatcher=True)
    assert queue.calls[0][2] == "d1-live-test-7"
    capture.assert_awaited_once_with("server-dispatcher", 321, answer.usage, agent="D1", item=7, task_id="test-card")
    payload = next(call.args[2] for call in writes.await_args_list if call.args[2].get("last_item_id") == 7)
    assert payload["mode"] == "live" and payload["queue"] == "agent.office" and payload["delivery_queue"]
    assert payload["last_item_id"] == 7 and payload["last_result_at"] and payload["room_status"] == "ready"
    assert live_dispatcher.is_fresh(payload, live.utc_naive_now())
    assert pulse_file.exists()
    assert writes.await_args.args[2]["error"] == "stopped"


@pytest.mark.asyncio
async def test_commit_error_retries_ticket_and_marks_pulse_unavailable(
    owner_control, monkeypatch, tmp_path,
):
    stop = asyncio.Event()
    retry = AsyncMock()
    ticket = {"id": "501", "fence": "test"}
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    pending = [ticket]
    monkeypatch.setattr(live.jobs, "reserve", AsyncMock(side_effect=lambda _: pending.pop() if pending else None))
    monkeypatch.setattr(live.jobs, "retry", retry)

    async def broken(*args, **kwargs):
        raise OSError("test-only details")

    async def put(kind, key, body):
        if body["error"] == "OSError":
            stop.set()

    writes = AsyncMock(side_effect=put)
    monkeypatch.setattr(live.studio, "put", writes)
    monkeypatch.setattr(live.rapid, "process_event", broken)
    pulse_file = tmp_path / "pulse"
    async with asyncio.timeout(5):
        await live.run_live(ports(FakeQueue(ok_result()), Clock(T0)), stop, pulse_file)
    assert retry.await_args.args[:2] == (jobs.INPUT, ticket)
    payload = next(call.args[2] for call in writes.await_args_list if call.args[2]["error"] == "OSError")
    assert payload["status"] == "error" and payload["error"] == "OSError"
    assert not live_dispatcher.is_fresh(payload, live.utc_naive_now())


@pytest.mark.asyncio
async def test_route_preflight_refusal_never_reserves_a_live_job(owner_control, monkeypatch, tmp_path):
    stop = asyncio.Event()
    reserve = AsyncMock()
    queue = FakeQueue(ok_result())
    monkeypatch.setattr(queue, "readiness_error", AsyncMock(return_value="subscription_project_not_allowed"))
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(live.jobs, "reserve", reserve)

    async def put(kind, key, body):
        if body["error"] == "stopped":
            return
        assert body["status"] == "error" and body["error"] == "subscription_project_not_allowed"
        stop.set()

    monkeypatch.setattr(live.studio, "put", put)
    async with asyncio.timeout(5):
        await live.run_live(ports(queue, Clock(T0)), stop, tmp_path / "pulse")
    reserve.assert_not_awaited()
    delivery_loop.server.run_one.assert_not_awaited()
    assert not queue.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status,data,expected", [
    (200, {"queue": "agent.office", "ready": True}, None),
    (200, {"queue": "unrelated", "ready": True}, "queue_unready"),
    (200, {"queue": "agent.office", "ready": False, "reason": "queue_inactive"}, "queue_inactive"),
    (200, {"queue": "agent.office", "ready": False, "reason": "subscription_not_configured"},
     "subscription_not_configured"),
    (403, {}, "project_denied"),
    (404, {}, "preflight_unavailable"),
    (503, {}, "preflight_unavailable"),
])
async def test_preflight_uses_only_read_endpoint(status, data, expected):
    async def gateway(request):
        assert request.method == "GET" and request.url.path == "/v1/queues/agent.office/readiness"
        assert request.url.params["require_subscription"] == "true"
        assert request.headers["X-Project-Key"] == "fixture-key"
        return httpx.Response(status, json=data)

    async with broker_http("fixture-key", httpx.MockTransport(gateway)) as http:
        assert await QueueClient(http, "https://example.test").readiness_error() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("candidates,route", [(["given"], "linked"), (["different"], "memory")])
async def test_model_can_link_only_to_a_confirmed_candidate(candidates, route):
    clock = Clock(T0)

    class Context(FakeContext):
        async def event(self, event_id, budget_ms):
            return ContextResult({"thread": [{"text": "Предыдущее поручение"}],
                                  "open_tasks": candidates}, "ok")

    queue = FakeQueue(ok_result(json.dumps({"reaction": "assign", "same_task_id": "given"})))
    decision = await decide(item(), ports(queue, clock, Context()), idem_prefix="d1-live")
    result = live._route(decision)
    assert result["route"] == route
    assert result["linked"] == ("given" if route == "linked" else None)
    assert result["review"] is (route == "memory")


@pytest.mark.asyncio
async def test_live_budget_allows_a_second_provider_after_the_short_shadow_budget(sqlite_db):
    clock = Clock(T0)

    class Queue(FakeQueue):
        async def ask(self, messages, deadline_s, idem_key):
            assert 23 < deadline_s <= 57
            clock.at += timedelta(seconds=23)
            return self.result

    result = await decide(item(), ports(Queue(ok_result()), clock), idem_prefix="d1-live", live=True, project="personal")
    assert result.reaction == "reply_needed" and result.decision_ms == 23000
    assert result.sla_state == "in_time" and len(result.attempts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("live_mode", [False, True])
async def test_pending_job_is_cancelled_only_in_live(sqlite_db, monkeypatch, live_mode):
    calls = []

    async def gateway(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/jobs":
            return httpx.Response(202, json={"job_id": 17, "status": "pending"})
        assert request.url.path == "/v1/jobs/17/cancel"
        return httpx.Response(200, json={"status": "cancelled"})

    async def poll(client, base, job_id, *, ceiling, **kwargs):
        assert job_id == 17
        assert ceiling < 56.5 if live_mode else ceiling <= 57
        raise BrokerJobPending(job_id, ceiling)

    monkeypatch.setattr("server_dispatcher.queue_client.poll_job", poll)
    async with broker_http("fixture-key", httpx.MockTransport(gateway)) as http:
        queue = QueueClient(http, "https://example.test", cancel_pending=live_mode)
        result = await queue.ask(_agent_input(), 57, "test-job")
    assert result.error_kind == "deadline"
    assert calls == ([("POST", "/v1/jobs"), ("POST", "/v1/jobs/17/cancel")] if live_mode
                     else [("POST", "/v1/jobs")])


@pytest.mark.asyncio
async def test_a_lost_lease_interrupts_an_inflight_decision(monkeypatch):
    ticket = {"id": "501", "fence": "fixture"}
    started, cancelled = asyncio.Event(), asyncio.Event()
    renewals = iter([True, False])

    async def process(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def renew(kind, picked):
        assert kind == jobs.INPUT and picked is ticket
        await started.wait()
        return next(renewals)

    monkeypatch.setattr(live, "LEASE_RENEW_S", 0)
    monkeypatch.setattr(live.rapid, "process_event", process)
    monkeypatch.setattr(live.jobs, "renew", renew)
    with pytest.raises(live.LiveLeaseLost):
        await live._process(ticket, AsyncMock())
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_parallel_live_jobs_keep_distinct_fences_and_shutdown_invalidates_pulse(
    owner_control, monkeypatch, tmp_path,
):
    stop, second_done = asyncio.Event(), asyncio.Event()
    pending = [{"id": "501", "fence": "first"}, {"id": "502", "fence": "second"}]
    order = []
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(live.jobs, "reserve", AsyncMock(side_effect=lambda _: pending.pop(0) if pending else None))

    async def process(ticket, **kwargs):
        if ticket["id"] == "501":
            await second_done.wait()
        order.append((ticket["id"], ticket["fence"]))
        if ticket["id"] == "502":
            second_done.set()
        return rapid.DispatcherReceipt(int(ticket["id"]), "ready")

    async def put(kind, key, body):
        if len(order) == 2:
            stop.set()

    writes = AsyncMock(side_effect=put)
    monkeypatch.setattr(live.studio, "put", writes)
    monkeypatch.setattr(live.rapid, "process_event", process)
    async with asyncio.timeout(3):
        await live.run_live(ports(FakeQueue(ok_result()), Clock(T0)), stop, tmp_path / "pulse")
    assert order == [("502", "second"), ("501", "first")]
    assert not live_dispatcher.is_fresh(writes.await_args.args[2], live.utc_naive_now())

@pytest.mark.asyncio
@pytest.mark.parametrize("job_state,allowed", [
    ("specialist", True), ("fallback", True), ("running", False), (None, False),
])
async def test_late_worker_may_only_finish_delegated_work(sqlite_db, monkeypatch, job_state, allowed):
    from dashboard.console.inbox import dispatch, repo

    monkeypatch.setenv("DISPATCHER_MODE", "live")
    monkeypatch.setattr(live_dispatcher, "utc_naive_now", lambda: T0)
    await state.put(live_dispatcher.KIND, live_dispatcher.KEY, {
        "mode": "live", "status": "ok", "checked_at": T0.isoformat(),
    })
    await state.put("inbox", "config", {"enabled": True, "fast_dispatch": True, "lock": "held"})
    if job_state:
        await state.put(jobs.INPUT, "10", {"state": job_state})
    await state.put(repo.RECEIPT, "10", {"decision": "pending"})
    async with state.atomic():
        assert not await dispatch.legacy_owns_event(10, "old")
        assert await dispatch.legacy_owns_event(10, "held") is allowed
        await state.put(repo.RECEIPT, "10", {"decision": "memory"})
        assert not await dispatch.legacy_owns_event(10, "held")


def _agent_input(text="inbox event"):
    from server_dispatcher.prompt import GOAL
    return [{"role": "system", "content": GOAL}, {"role": "user", "content": text}]


@pytest.mark.asyncio
async def test_owner_reread_after_archive_window_uses_current_project_rules(sqlite_db):
    queue = FakeQueue(ok_result())
    old = item(occurred_at=T0 - timedelta(days=20))
    decision = await decide(old, ports(queue, Clock(T0)), live=True, project="personal",
                            renew_budget=True, idem_prefix="owner-reread",
                            related_example={"current_question": "Что уточнить?", "examples": []})
    assert decision.reaction == "reply_needed"
    assert len(queue.calls) == 1
    assert "Что уточнить?" in str(queue.calls[0][0])
    ordinary = await decide(old, ports(queue, Clock(T0)), live=True, project="personal", idem_prefix="normal")
    assert ordinary.decided_by == "rule:archive" and len(queue.calls) == 1


@pytest.mark.parametrize(("pulse", "expected"), [
    ({"last_result_at": T0.isoformat(), "last_item_id": 7}, (T0, 7)),
    ({"last_result_at": None, "last_item_id": None}, (None, None)),
    ({"last_result_at": "вчера", "last_item_id": 7}, (None, None)),
    (None, (None, None)),
])
def test_restart_keeps_the_last_finished_input(pulse, expected):
    assert live._last_done(pulse) == expected


@pytest.mark.asyncio
async def test_first_pulse_after_a_restart_repeats_the_last_result(owner_control, monkeypatch, tmp_path):
    stop, seen = asyncio.Event(), []

    async def find(kind, key):
        if kind == live_dispatcher.KIND:
            return {"last_result_at": T0.isoformat(), "last_item_id": 7}
        return {"enabled": True, "fast_dispatch": True}

    async def put(kind, key, body):
        seen.append(body)
        stop.set()

    monkeypatch.setattr(live.studio, "find", find)
    monkeypatch.setattr(live.studio, "put", put)
    monkeypatch.setattr(live.jobs, "reserve", AsyncMock(return_value=None))
    async with asyncio.timeout(5):
        await live.run_live(ports(FakeQueue(ok_result()), Clock(T0)), stop, tmp_path / "pulse")
    assert (seen[0]["last_item_id"], seen[0]["last_result_at"]) == (7, T0.isoformat())


@pytest.mark.asyncio
@pytest.mark.parametrize("over,route,reaction,outcome", [
    # The dispatcher finished the input itself and says what came out of it.
    ({"needs_executor": False, "result": "Встреча уже перенесена на среду"}, "memory", "no_action",
     "Встреча уже перенесена на среду"),
    # Without a result nothing is finished, so the work is not lost.
    ({"needs_executor": False, "result": " "}, "research", "assign", ""),
    ({"needs_executor": "false", "result": "Готово"}, "research", "assign", ""),
    ({"needs_executor": True, "result": "Готово"}, "research", "assign", ""),
    ({"result": "Готово"}, "research", "assign", ""),
    # A product change always belongs to a developer.
    ({"needs_executor": False, "result": "Готово", "task": {"title": "Исправить", "type": "tech"}}, "tech", "assign", ""),
    ({"needs_executor": False, "result": "Готово", "task": {"title": "Оплатить", "type": "finance"}}, "finance", "assign", ""),
    # The owner still has to answer, so the input keeps waiting.
    ({"needs_executor": False, "needs_reply": True, "result": "Черновик: да"}, "memory", "reply_needed", "Черновик: да"),
    ({"reaction": "reply_needed", "result": "Черновик: да, подходит"}, "memory", "reply_needed", "Черновик: да, подходит"),
    ({"reaction": "reply_needed", "needs_executor": True, "result": "Черновик"}, "reply", "reply_needed", ""),
    ({"reaction": "no_action", "reason": "Уже оплачено"}, "memory", "no_action", "Уже оплачено"),
    ({"reaction": "security_alert", "result": "Готово"}, "ops", "security_alert", ""),
])
async def test_only_work_for_an_executor_becomes_an_office_task(over, route, reaction, outcome):
    body = {"reaction": "assign", "task": {"title": "Сравнить", "type": "research"}, "confidence": .9, **over}
    decision = await decide(item(), ports(FakeQueue(ok_result(json.dumps(body))), Clock(T0)), idem_prefix="d1-live")
    routed = live._route(decision)
    assert (routed["route"], routed["_dispatcher"]["reaction"], routed["outcome"]) == (route, reaction, outcome)
    assert not routed["review"]


@pytest.mark.asyncio
async def test_prompt_asks_for_a_result_instead_of_a_handover():
    queue = FakeQueue(ok_result())
    await decide(item(), ports(queue, Clock(T0)), idem_prefix="d1-live")
    system = queue.calls[0][0][0]["content"]
    assert "needs_executor" in system and "result" in system


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_a_repeated_manual_retry_asks_the_model_again(sqlite_db, monkeypatch, changed):
    """The Broker keeps the answer of a key and refuses the key with another body."""
    jobs_by_key = {}

    async def gateway(request):
        key, body = request.headers["Idempotency-Key"], request.content
        if key in jobs_by_key and jobs_by_key[key][0] != body:
            return httpx.Response(409, json={"error": "idempotency_conflict"})
        reaction = "no_action" if jobs_by_key else "ignore"  # the first answer names an unknown reaction
        _, answer = jobs_by_key.setdefault(key, (body, json.dumps({"reaction": reaction, "confidence": 0.9})))
        return httpx.Response(200, json={"status": "done", "text": answer})

    monkeypatch.setattr(live.repo, "get", AsyncMock(return_value=item()))
    row = {"id": 501, "project": "personal", "_renew_budget": True}
    async with broker_http("fixture-key", httpx.MockTransport(gateway)) as http:
        runtime = ports(QueueClient(http, "https://example.test"), Clock(T0))
        taken = []
        for fence in ("first", "second"):
            # Every press of the button resets the job, so the tickets differ only by the lease.
            _, decision = await live.decide_row(
                runtime, {"id": "501", "manual_retry": True, "fence": fence}, row, 20)
            taken.append((decision.decided_by == "rule:model_unavailable", decision.reaction))
            if changed:
                monkeypatch.setattr("server_dispatcher.queue_client.MAX_TOKENS", 999)
    assert taken[0][0] and taken[1] == (False, "no_action") and len(jobs_by_key) == 2
