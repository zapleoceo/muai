"""Owner console uses only the dedicated, protected Sniffer MCP scope."""
from __future__ import annotations

import json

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
        for part in ("overview", "inventory", "session", "chain", "requests/1", "users/1"):
            assert (await anon.get(f"{BASE}/{part}")).status_code == 401
        assert (await anon.post(BASE + "/session/start", json={}, headers=SAME)).status_code == 401
    async with client(app) as owner:
        for part in ("session/start", "session/verify", "reject-retry"):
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
