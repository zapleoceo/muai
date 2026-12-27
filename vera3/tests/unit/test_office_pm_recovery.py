"""Crash/reclaim boundaries for Office PM submissions. All Broker calls are local fakes."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard.console import office_pm as pm
from dashboard.console.studio_team import state as st
from office_pm_helpers import subscription
from test_office_pm import retry, submit
from vera_shared.llm import agent_registry, broker_client, broker_conn
from vera_shared.office.request_terms import terms

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("before_id", [True, False])
async def test_restart_replays_key_only_before_id(sqlite_db, monkeypatch, before_id):
    key = (await submit())["task_id"]
    with monkeypatch.context() as m:
        answer, _ = subscription(m).return_value
        policy = pm._policy
    monkeypatch.setattr(pm, "_policy", policy)
    posted = []

    def post(req):
        assert req.url.params["queue"] == "agent.office.pm"
        assert json.loads(req.content)["labels"] == {"agent": "pm", "prompt_version": "0", "employee": "pm",
                                                   "employee_version": "0", "tool_version": "0"}
        posted.append((req.headers["Idempotency-Key"], req.content))
        if before_id and len(posted) == 1:
            raise asyncio.CancelledError
        return httpx.Response(200, json={"job_id": 91})

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=client))
        monkeypatch.setattr(broker_conn, "BROKER_URL", "https://broker.invalid")
        poll = AsyncMock(side_effect=[asyncio.CancelledError, RuntimeError("broken poll"), (answer, {})])
        monkeypatch.setattr(broker_client, "_poll_job", poll)
        with pytest.raises(asyncio.CancelledError):
            await pm.tick()
        if before_id:
            assert (await st.require(pm.KIND, key))["broker_job"] is None
            with pytest.raises(asyncio.CancelledError):
                await retry(key)
        saved = await st.require(pm.KIND, key)
        assert saved["broker_job"] == 91 and saved["prompt_version"] == "0"
        assert len(posted) == (2 if before_id else 1)
        assert all(x == posted[0] for x in posted)
        await retry(key)
        assert (await st.require(pm.KIND, key))["broker_job"] == 91
        await retry(key)
        assert (await st.require(pm.KIND, key))["brief"]
        assert len(posted) == (2 if before_id else 1)
        assert [call.args[1] for call in poll.await_args_list] == [91, 91, 91]


@pytest.mark.parametrize("change", ["policy", "prompt"])
async def test_changed_instructions_clear_old_id_before_post(sqlite_db, monkeypatch, change):
    broker = subscription(monkeypatch)
    key = (await submit())["task_id"]
    broker.side_effect = [pm.BrokerJobPending(45, 1), asyncio.CancelledError]
    await pm.tick()
    previous = await st.require(pm.KIND, key)
    assert previous["broker_job"] == 45
    if change == "policy":
        pm._policy.return_value.receipt = {"version": 2}
    else:
        await agent_registry.save_prompt("pm", "updated PM", 0)
    with pytest.raises(asyncio.CancelledError):
        await retry(key)
    current = await st.require(pm.KIND, key)
    assert current["broker_job"] is None and current["broker_key"] != previous["broker_key"]
    assert current["prompt_version"] == ("1" if change == "prompt" else "0")
    assert current["policy"] == pm._policy.return_value.receipt
    assert broker.await_args.kwargs["resume_job_id"] is None
    with pytest.raises(ValueError, match="superseded"):
        await broker.await_args_list[0].kwargs["on_submitted"](999, "0")
    assert (await st.require(pm.KIND, key))["broker_job"] is None


@pytest.mark.parametrize("terminal", [pm.BrokerJobErrored(45, "failed"), pm.BrokerJobGone(45), ("{}", {})])
async def test_terminal_job_gets_fresh_key_after_poll_only(sqlite_db, monkeypatch, terminal):
    broker = subscription(monkeypatch)
    key = (await submit())["task_id"]
    broker.side_effect = [pm.BrokerJobPending(45, 1), terminal, broker.return_value]
    await pm.tick()
    await retry(key)
    await retry(key)
    first, poll, fresh = (c.kwargs for c in broker.await_args_list)
    assert poll["resume_only"] and poll["resume_job_id"] == 45
    assert not fresh["resume_only"] and fresh["resume_job_id"] is None
    assert first["idempotency_key"] == poll["idempotency_key"] != fresh["idempotency_key"]


async def test_changed_prompt_between_reservation_and_post(sqlite_db, monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=client))
    await agent_registry.save_prompt("pm", "changed", 0)
    with pytest.raises(ValueError, match="changed before submission"):
        await broker_client.chat_async_via_broker(
            agent="pm", queue="agent.office.pm", require_queue=True, expected_prompt_version="0",
            messages=[{"role": "system", "content": pm.TEMPLATES["pm"]}, {"role": "user", "content": "request"}])
    client.post.assert_not_called()


async def test_cached_brief_invalidated_after_prompt_edit(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch)
    key = (await submit())["task_id"]
    with monkeypatch.context() as m:
        m.setattr(pm, "_publish", AsyncMock(side_effect=RuntimeError("storage")))
        await pm.tick()
    old = await st.require(pm.KIND, key)
    assert old["brief"] and old["state"] == "retry"
    await agent_registry.save_prompt("pm", "updated PM", 0)
    broker.side_effect = pm.BrokerJobPending(46, 1)
    await retry(key)
    live = await st.require(pm.KIND, key)
    assert live["brief"] is None and live["broker_job"] == 46
    assert live["prompt_version"] == "1" and live["broker_key"] != old["broker_key"]


async def test_protocol_precedes_rules_without_changing_existing_reservations(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch)
    key = (await submit())["task_id"]
    await pm.tick()
    row = await st.require(pm.KIND, key)
    assert row["broker_key"].startswith("office-pm-v3-")
    for key in (row["broker_key"], "office-pm-v2-reserved", "office-pm-legacy"):
        reservation = dict(row, trusted=False, broker_key=key)
        await pm._prepare(reservation, "project-specific")
        system, user = broker.await_args.kwargs["messages"]
        text = system["content"]
        assert (text.index("Верни объект JSON") < text.index("project-specific")) is (key != "office-pm-legacy")
        assert ("Передай work_estimate" in text) is (key == row["broker_key"])
        assert terms(owner=False) in text
        assert json.loads(user["content"])["trusted"] is False
