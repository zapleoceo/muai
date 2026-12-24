"""Console screens exposed as read tools. All network boundaries are local stubs."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from console_kit import seed_guard_hit, seed_tasks
from dashboard.console import cf_connect, deps, routes, sites, studio, studio_broker
from dashboard.console.department import factories, mcp
from dashboard.console.overview_contracts import (
    ActiveTask,
    Executor,
    Overview,
    TaskBrief,
)
from dashboard.console.sites_contracts import SitesView
from fastapi import HTTPException
from vera_shared import control
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow, HubCallRow, HubUpstreamRow

pytestmark = pytest.mark.asyncio


async def read(name: str, **kwargs: object) -> dict:
    return await mcp.call(name, kwargs, "read", document_ids=[], allowed=[name])


async def test_executor_sessions_and_guard_journal(sqlite_db):
    await seed_tasks()
    await seed_guard_hit()
    overview = await read("office.executors")
    actor = next(e for e in overview["items"] if e["session_name"] == "s-1")
    assert actor["agent"] == "claude" and actor["state"] == "busy"
    assert [item["task_id"] for item in actor["tasks"]] == ["T-held"]
    assert "abcdef123456" not in json.dumps(overview)
    guards = await read("office.guards")
    assert guards["available"] and guards["items"] and "history" in guards
    assert guards["hits"][0]["task_id"] == "T-held"


async def test_executor_tool_keeps_online_sessions_and_offline_sessions_with_tasks(sqlite_db, monkeypatch):
    lease = datetime(2026, 12, 23, 12, tzinfo=UTC)
    task = ActiveTask(room="main", task_id="T-1", title="Проверка",
                      brief=TaskBrief(room="main", task_id="T-1", label="Проверка", lease_until=lease))
    offline = Executor(agent="codex", session="offline", online=False, assigned=[], state="offline",
                       last_seen_at=None, tasks=[], done_7d=2)
    overview = Overview(generated_at=datetime.now(UTC), flow=[], sla_days=[], executors=[
        offline,
        offline.model_copy(update={"session": "online", "online": True, "state": "online"}),
        offline.model_copy(update={"session": "holding", "tasks": [task], "state": "busy"}),
        offline.model_copy(update={"session": "assigned", "assigned": [task]}),
    ])
    monkeypatch.setattr(routes, "get_overview", AsyncMock(return_value=overview))

    result = await read("office.executors")
    assert [item["session_name"] for item in result["items"]] == ["online", "holding", "assigned"]
    assert result["hidden_offline"] == 1
    card = {"room": "main", "task_id": "T-1", "title": "Проверка", "held": False, "lease_until": "2026-12-23T12:00:00Z"}
    assert result["items"][1]["tasks"] == [card] and result["items"][2]["assigned"] == [card]


async def test_site_status_and_analytics(monkeypatch):
    monkeypatch.setattr(cf_connect, "_stored", AsyncMock(return_value=None))
    monkeypatch.setenv("CF_ANALYTICS_TOKEN", "private")
    assert await read("office.cloudflare") == {"connected": True, "verified_at": None}
    monkeypatch.setattr(deps, "site_analytics", AsyncMock(return_value=sites.NotConnectedAnalytics()))
    empty = await read("office.sites")
    assert not empty["available"] and "visits" not in empty
    assert empty["host"] == sites.DEFAULT_HOST and empty["days"] == 7
    adapter = AsyncMock()
    adapter.report.return_value = SitesView(available=True, host="local.test", days=2, visits=17)
    monkeypatch.setattr(deps, "site_analytics", AsyncMock(return_value=adapter))
    assert (await read("office.sites", host="local.test", days=2))["visits"] == 17
    adapter.report.assert_awaited_once_with("local.test", 2)
    for args in ({"days": 0}, {"days": 31}, {"host": "https://invalid/"}, {"token": "x"}):
        with pytest.raises(HTTPException) as error:
            factories.validate("office.sites", args)
        assert error.value.status_code == 422


async def test_vera_settings_projection(monkeypatch):
    values = {s.key: s.default for s in control.SETTINGS}
    values["private"] = "private"
    monkeypatch.setattr(control, "get_settings_values", AsyncMock(return_value=values))
    result = await read("vera.settings")
    assert {s["key"] for s in result["items"]} == studio.EDITABLE
    assert "private" not in json.dumps(result)


async def test_connections_and_log_have_no_credentials(sqlite_db):
    async with get_session() as session:
        session.add(HubUpstreamRow(project="other", slug="calendar", title="Календарь",
                                   secret_enc="private", url="https://private.invalid"))
        session.add(HubAgentRow(name="client", token_hash="private", note="private"))
        session.add(HubCallRow(agent="client", method="tools/call", tool="calendar",
                               status="ok", duration_ms=12, error="private"))
    connections = await read("vera.connections")
    assert connections["endpoints"][0]["title"] == "Календарь"
    assert connections["members"][0]["name"] == "client"
    event = (await read("vera.hublog"))["items"][0]
    assert event["tool"] == "calendar" and event["duration_ms"] == 12
    assert "private" not in json.dumps([connections, event])
    assert not {"arguments", "response", "error"}.intersection(event)


async def test_job_is_scoped_to_studio_and_read_only(monkeypatch):
    stub = AsyncMock(return_value={"job_id": 8, "status": "done", "text": "token=abcdef123456",
                                   "labels": {"source": "vera-studio", "private": "private"}})
    monkeypatch.setattr(studio_broker, "request", stub)
    result = await read("broker.job", job_id=8)
    assert result["status"] == "done" and "abcdef123456" not in result["text"]
    assert "labels" not in result
    stub.assert_awaited_once_with("jobs/8")
    stub.return_value = {"job_id": 8, "labels": {"source": "other"}}
    with pytest.raises(HTTPException) as error:
        await read("broker.job", job_id=8)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as invalid:
        await read("broker.job", job_id=8, cancel=True)
    assert invalid.value.status_code == 422 and stub.await_count == 2
