"""Threads adapter registration and tool behavior through the hub registry."""
from __future__ import annotations

import time

import pytest
from threads_kit import ThreadsServer
from vera_hub.threads_mcp import PROPERTIES, ThreadsConnector
from vera_hub.upstreams import Registry, Upstream
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.threads import repo, service

pytestmark = pytest.mark.asyncio


async def test_registry_builds_inprocess_client_and_credentials_are_not_in_command(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", "test-key-" * 8)
    await service.ensure_connector()
    await repo.swap(repo.GRANT, 0, {"access_token": "long-token", "user_id": "42",
                                   "expires_at": time.time() + 86400})
    row = (await list_upstreams())[0]
    up = Upstream.of(row)
    registry = Registry()
    try:
        client = registry._client(up)
        assert isinstance(client, ThreadsConnector)
        assert up.secret_enc is None and up.auth_kind == "none"
        assert not up.blocker()
        result = await registry.call(up, "tools/list", {})
        assert {t["name"] for t in result["tools"]} == set(PROPERTIES)
        assert all(t["annotations"]["readOnlyHint"] for t in result["tools"] if t["name"] == "profile")
    finally:
        await registry.close()


async def test_mcp_no_login_error_and_profile_success(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", "test-key-" * 8)
    server = ThreadsServer()
    async with server.client() as http:
        connector = ThreadsConnector(http)
        result = await connector.request("tools/call", {"name": "profile"})
        assert result["isError"]
        await repo.swap(repo.GRANT, 0, {"access_token": "long-token", "user_id": "42",
                                       "expires_at": time.time() + 86400})
        result = await connector.request("tools/call", {"name": "profile"})
        assert not result["isError"] and result["structuredContent"]["id"] == "42"
        assert "long-token" not in str(result)
        result = await connector.request("tools/call", {"name": "profile", "arguments": {"access_token": "x"}})
        assert result["isError"]
    assert len(server.calls) == 1
