"""Live pulse, persisted evidence, and the automatic fallback boundary."""
import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard.console.inbox import jobs, rapid, worker
from dashboard.console.studio_team import state
from server_dispatcher import live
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
from vera_shared.office.dispatcher_names import LEGACY_DISPATCHER
from vera_shared.office.task_intake import route_for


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
async def test_d1_pass_uses_the_leased_job_and_reports_actual_result(monkeypatch, tmp_path):
    stop = asyncio.Event()
    writes = AsyncMock()
    ticket = {"id": "501", "fence": "test"}
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(live.studio, "put", writes)
    monkeypatch.setattr(live.repo, "get", AsyncMock(return_value=item()))
    monkeypatch.setattr(live.jobs, "reserve", AsyncMock(return_value=ticket))
    queue = FakeQueue(ok_result())

    async def process(picked, *, agent):
        assert picked is ticket
        verdict = await agent({"id": 501}, 6)
        assert verdict["route"] == "reply"
        assert verdict["_dispatcher"]["attempts"][-1]["model"] == "m2"
        stop.set()
        return rapid.DispatcherReceipt(7, "ready")

    monkeypatch.setattr(live.rapid, "process_event", process)
    pulse_file = tmp_path / "pulse"
    await live.run_live(ports(queue, Clock(T0)), stop, pulse_file)
    live.jobs.reserve.assert_awaited_once_with(jobs.INPUT)
    assert queue.calls[0][2] == "d1-live-7"
    payload = writes.await_args.args[2]
    assert payload["mode"] == "live" and payload["queue"] == "agent.office"
    assert payload["last_item_id"] == 7 and payload["last_result_at"] and payload["room_status"] == "ready"
    assert live_dispatcher.is_fresh(payload, live.utc_naive_now())
    assert pulse_file.exists()


@pytest.mark.asyncio
async def test_commit_error_retries_ticket_and_marks_pulse_unavailable(monkeypatch, tmp_path):
    stop = asyncio.Event()
    writes = AsyncMock()
    retry = AsyncMock()
    ticket = {"id": "501", "fence": "test"}
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(live.studio, "put", writes)
    monkeypatch.setattr(live.jobs, "reserve", AsyncMock(return_value=ticket))
    monkeypatch.setattr(live.jobs, "retry", retry)

    async def broken(*args, **kwargs):
        stop.set()
        raise OSError("test-only details")

    monkeypatch.setattr(live.rapid, "process_event", broken)
    pulse_file = tmp_path / "pulse"
    await live.run_live(ports(FakeQueue(ok_result()), Clock(T0)), stop, pulse_file)
    assert retry.await_args.args[:2] == (jobs.INPUT, ticket)
    payload = writes.await_args.args[2]
    assert payload["status"] == "error" and payload["error"] == "OSError"
    assert not live_dispatcher.is_fresh(payload, live.utc_naive_now())
    assert not pulse_file.exists()


@pytest.mark.asyncio
async def test_route_preflight_refusal_never_reserves_a_live_job(monkeypatch, tmp_path):
    stop = asyncio.Event()
    reserve = AsyncMock()
    queue = FakeQueue(ok_result())
    monkeypatch.setattr(queue, "readiness_error", AsyncMock(return_value="subscription_project_not_allowed"))
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(live.jobs, "reserve", reserve)

    async def put(kind, key, body):
        assert body["status"] == "error" and body["error"] == "subscription_project_not_allowed"
        stop.set()

    monkeypatch.setattr(live.studio, "put", put)
    await live.run_live(ports(queue, Clock(T0)), stop, tmp_path / "pulse")
    reserve.assert_not_awaited()
    assert not queue.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("status,data,expected", [
    (200, {"queue": "agent.office", "ready": True}, None),
    (200, {"queue": "unrelated", "ready": True}, "queue_unready"),
    (200, {"queue": "agent.office", "ready": False, "reason": "inactive"}, "inactive"),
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
