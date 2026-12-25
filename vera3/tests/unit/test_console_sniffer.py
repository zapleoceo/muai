"""Owner console uses only the dedicated, protected Sniffer MCP scope."""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import sniffer
from fastapi import HTTPException
from vera_shared.hub.names import allowed, normalize_allow

BASE = "/console/api/sniffer"
SAME = {"sec-fetch-site": "same-origin"}
pytestmark = pytest.mark.asyncio


async def test_sniffer_owner_grant_requires_an_explicit_scope():
    assert not allowed(["*"], "sniffer", "owner")
    assert not allowed(["sniffer"], "sniffer", "owner")
    assert allowed(["sniffer"], "sniffer", "catalog")
    assert allowed(["sniffer/owner"], "sniffer", "owner")
    assert not allowed(["sniffer/owner"], "sniffer", "catalog")
    assert normalize_allow(["*", "sniffer", "sniffer/owner"]) == ["*", "sniffer/owner"]


async def test_sniffer_facade_refuses_unauthenticated_and_cross_origin(sqlite_db, monkeypatch):
    async def unexpected_call(*args, **kwargs):
        pytest.fail("An unauthorized request reached MCP")

    monkeypatch.setattr(sniffer, "_call", unexpected_call)
    app = console_app()
    async with client(app, signed_in=False) as anon:
        for part in ("overview", "inventory", "session", "chain", "agent-settings", "requests/1", "users/1"):
            assert (await anon.get(f"{BASE}/{part}")).status_code == 401
        assert (await anon.post(BASE + "/session/start", json={}, headers=SAME)).status_code == 401
    async with client(app) as owner:
        for part in ("session/start", "session/verify", "reject-retry", "agent-settings"):
            assert (await owner.post(f"{BASE}/{part}", json={}, headers={"origin": "https://other.invalid"})).status_code == 403
        invalid_code = "test-code-must-not-appear"
        malformed = await owner.post(BASE + "/session/verify", headers=SAME,
                                     json={"flow_id": "a" * 22, "code": invalid_code})
        assert malformed.status_code == 422
        assert invalid_code not in malformed.text
        unavailable = await owner.get(BASE + "/requests/9223372036854775808")
        assert unavailable.status_code == 422


async def test_sniffer_only_sends_private_arguments_and_checks_upstream_result(sqlite_db, monkeypatch):
    http_client = httpx.AsyncClient
    monkeypatch.setenv("SNIFFER_OWNER_HUB_TOKEN", "test-grant-scope")
    seen: list[dict] = []

    def receive(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://mcp-hub:8000/hub/mcp"
        assert request.headers["authorization"] == "Bearer test-grant-scope"
        assert "cookie" not in request.headers
        body = json.loads(request.content)
        seen.append(body["params"])
        if body["params"]["name"] == "sniffer__owner__request_detail":
            return httpx.Response(200, json={"error": {"message": "private upstream error"}})
        return httpx.Response(200, json={"result": {"structuredContent": {"status": "saved"}}})

    async with client(console_app()) as owner:
        with monkeypatch.context() as patch:
            patch.setattr(sniffer.httpx, "AsyncClient", lambda **kwargs: http_client(
                **kwargs, transport=httpx.MockTransport(receive)))
            response = await owner.post(BASE + "/session/verify", headers=SAME,
                                        json={"flow_id": "a" * 22, "code": "01234"})
            failure = await owner.get(BASE + "/requests/41")
        assert response.json() == {"status": "saved"}
        assert response.headers["cache-control"] == "no-store"
        assert failure.status_code == 503
        assert "private upstream error" not in failure.text
    assert seen == [
        {"name": "sniffer__owner__session_verify", "arguments": {"flow_id": "a" * 22, "code": "01234", "password": ""}},
        {"name": "sniffer__owner__request_detail", "arguments": {"request_id": 41}},
    ]


async def test_sniffer_failure_is_logged_without_token_or_body(monkeypatch, caplog):
    http_client = httpx.AsyncClient
    monkeypatch.setenv("SNIFFER_OWNER_HUB_TOKEN", "test-grant-scope")
    replies = iter([httpx.Response(500, text="private upstream error"),
                    httpx.Response(200, json={"error": {"message": "private upstream error"}})])
    monkeypatch.setattr(sniffer.httpx, "AsyncClient", lambda **kwargs: http_client(
        **kwargs, transport=httpx.MockTransport(lambda request: next(replies))))
    caplog.set_level(logging.WARNING, logger=sniffer.__name__)
    for _ in range(2):
        with pytest.raises(HTTPException) as failure:
            await sniffer._call("overview")
        assert failure.value.status_code == 503
    assert "tool=overview error=HTTPStatusError status=500" in caplog.text
    assert "tool=overview error=InvalidReply status=200" in caplog.text
    monkeypatch.delenv("SNIFFER_OWNER_HUB_TOKEN")
    with pytest.raises(HTTPException):
        await sniffer._call("inventory")
    assert "tool=inventory error=NotConfigured" in caplog.text
    for secret in ("test-grant-scope", "private upstream error", "mcp-hub"):
        assert secret not in caplog.text


async def test_sniffer_chain_reports_only_observed_queue_model(sqlite_db, monkeypatch):
    async def queue_detail(name):
        assert name == "agent.sniffer"
        return {"name": name, "active_version": 2, "versions": [{"model": "configured-alias"}]}

    async def queue_stats(name, *, hours):
        assert (name, hours) == ("agent.sniffer", 24)
        return {"name": name, "jobs": 4, "last_served_model": "confirmed-provider-model"}

    monkeypatch.setattr(sniffer.broker_queues, "queue_detail", queue_detail)
    monkeypatch.setattr(sniffer.broker_queues, "queue_stats", queue_stats)
    async with client(console_app()) as owner:
        result = await owner.get(BASE + "/chain")
        assert result.json() == {"name": "agent.sniffer", "status": "configured", "active": True,
                                 "jobs_24h": 4, "last_served_model": "confirmed-provider-model"}

        async def missing_stats(name, *, hours):
            raise HTTPException(503)

        monkeypatch.setattr(sniffer.broker_queues, "queue_stats", missing_stats)
        result = await owner.get(BASE + "/chain")
        assert result.json() == {"name": "agent.sniffer", "status": "configured", "active": True}


async def test_settings_use_sniffer_storage_and_reject_stale_edits(sqlite_db, monkeypatch):
    state = {"version": 0, "enabled": True, "prompt": "Search", "max_turns": 2, "max_calls": 1,
             "deadline_s": 10, "queue": "agent.sniffer", "catalog_mode": "pilot"}
    writes = []

    async def remote(tool, arguments=None):
        if tool == "agent_settings":
            assert arguments is None
            return state
        assert tool == "agent_settings_update"
        writes.append(arguments)
        if arguments["expected_version"] != state["version"]:
            return {"error": "version_conflict"}
        state.update({k: v for k, v in arguments.items() if k != "expected_version"})
        state["version"] += 1
        return state

    monkeypatch.setattr(sniffer, "_call", remote)
    path = BASE + "/agent-settings"
    async with client(console_app()) as api:
        assert (await api.get(path)).json() == state
        edit = {"expected_version": 0, "enabled": False, "prompt": "  Updated  ",
                "max_turns": 8, "max_calls": 12, "deadline_s": 60}
        for invalid in ({"enabled": 1}, {"prompt": " "}, {"queue": "other"}, {"catalog_mode": "catalog"},
                        {"max_calls": 13}, {"max_turns": 1}, {"deadline_s": 61}, {"expected_version": -1}):
            result = await api.post(path, headers=SAME, json={**edit, **invalid})
            assert result.status_code == 422 and "Updated" not in result.text
        assert not writes
        saved = await api.post(path, headers=SAME, json=edit)
        assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
        assert writes == [{**edit, "prompt": "Updated"}]
        assert saved.json()["version"] == 1 and not saved.json()["enabled"]
        assert (await api.get(path)).json() == saved.json()
        assert (await api.post(path, headers=SAME, json=edit)).status_code == 409
        state.update(error="invalid_settings")
        assert (await api.get(path)).status_code == 422
        state.clear()
        state.update(private_key="do-not-echo")
        unavailable = await api.get(path)
        assert unavailable.status_code == 503 and "do-not-echo" not in unavailable.text
