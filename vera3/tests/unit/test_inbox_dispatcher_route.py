"""Office uses the dispatcher passport and projects only its active Broker route."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import test_console_broker_queues as broker_fixture
from console_kit import client, console_app
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
broker = broker_fixture.broker
PATH = "/console/api/inbox/dispatcher-route"


async def set_pulse(db, *, seconds_ago=0, queue="agent.custom"):
    checked = utc_naive_now() - timedelta(seconds=seconds_ago)
    async with db() as s:
        key = ("dispatcher_runtime", "live")
        row = await s.get(ConsoleStudioItemRow, key)
        body = {"mode": "live", "status": "ok", "queue": queue, "checked_at": checked.isoformat()}
        if row:
            row.body = body
        else:
            s.add(ConsoleStudioItemRow(kind=key[0], id=key[1], body=body))


@pytest.mark.usefixtures("sqlite_db")
async def test_office_route_owner_only_and_no_broker_read_without_queue(monkeypatch, broker):
    monkeypatch.setenv("DISPATCHER_MODE", "off")
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(PATH)).status_code == 401
    async with client(app) as owner:
        found = await owner.get(PATH)
        assert found.headers["cache-control"] == "no-store"
        assert found.json()["status"] == "no_queue" and found.json()["mode"] == "off"
    assert not broker["seen"]


async def test_office_route_uses_only_selected_active_version_and_real_pulse(sqlite_db, monkeypatch, broker):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    await set_pulse(sqlite_db)
    queue = {"name": "agent.custom", "active_version": 5, "versions": [
        {"version": 2, "status": "retired", "steps": [{"provider": "old"}]},
        {"version": 5, "status": "active", "steps": [
            {"provider": "codex-sub", "model": "codex-sub/fast", "follow_latest": True, "other": "private"},
            {"provider": "gemini", "model": "fallback", "tier": "free"},
        ]},
        {"version": 6, "status": "draft", "steps": [{"provider": "draft"}]},
    ]}
    broker["reply"] = httpx.Response(200, json=queue)
    async with client(console_app()) as owner:
        found = await owner.get(PATH)
        assert found.json() == {
            "status": "active", "queue": "agent.custom", "mode": "live", "alive": True, "version": 5,
            "steps": [{"provider": "codex-sub", "model": "codex-sub/fast", "tier": None, "follow_latest": True},
                      {"provider": "gemini", "model": "fallback", "tier": "free", "follow_latest": False}],
        }
        assert "private" not in found.text
        await set_pulse(sqlite_db, seconds_ago=120)
        assert (await owner.get(PATH)).json()["alive"] is False
    assert [(r.method, r.url.path) for r in broker["seen"]] == [("GET", "/management/queues/agent.custom")] * 2


@pytest.mark.parametrize(("upstream", "expected"), [
    (httpx.Response(200, json={"name": "agent.custom", "active_version": None}), "inactive"),
    (httpx.Response(404, json={"detail": "private"}), "missing"),
    (httpx.Response(200, json={"name": "agent.custom", "active_version": 5, "versions": []}), "broker_unavailable"),
    (httpx.Response(403, json={"detail": "private"}), "broker_unavailable"),
    (httpx.ConnectError("offline"), "broker_unavailable"),
])
async def test_office_distinguishes_inactive_missing_and_unavailable(sqlite_db, monkeypatch, broker, upstream, expected):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    await set_pulse(sqlite_db)
    broker["reply"] = upstream
    async with client(console_app()) as owner:
        answer = await owner.get(PATH)
    assert answer.status_code == 200 and "private" not in answer.text
    assert answer.json()["status"] == expected and answer.json()["steps"] == []


async def test_office_route_uses_only_a_valid_queue_name(sqlite_db, monkeypatch, broker):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    await set_pulse(sqlite_db, queue="invalid/path")
    async with client(console_app()) as owner:
        result = await owner.get(PATH)
    assert result.json()["status"] == "missing"
    assert not broker["seen"]
