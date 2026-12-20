"""Offline evidence for the current dashboard. No live credentials or external network."""

from unittest.mock import AsyncMock

import httpx
import pytest
from console_kit import BASE, client, console_app
from dashboard.console import secrets_repo
from dashboard.console import zalo_service as oa


@pytest.mark.asyncio
async def test_no_personal_access_even_with_verified_oa(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    external = []
    original = httpx.AsyncClient.send

    async def local_only(self, request, **kwargs):
        if request.url.host != "testserver":
            external.append(request.method)
            pytest.fail("Unexpected outbound HTTP")
        return await original(self, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_only)
    probe = AsyncMock(return_value="verified")
    monkeypatch.setattr(oa, "_probe", probe)
    path = "/console/api/connectors/zalo/"
    async with client(console_app()) as c:
        for state in ("new", "connected", "inactive"):
            row = await oa.zalo_summary()
            assert row["state"] == state
            assert row["personal"] == "unsupported"
            for action in ("chats", "history", "send"):
                assert (await c.post(path + action, json={})).status_code == 404
            assert await oa.zalo_summary() == row
            if state == "new":
                probe.assert_not_awaited()
                data = {"version": row["version"], "token": "fixture-" + "x" * 32}
                assert (await c.post(path + "connect", json=data)).json() == {"result": "verified"}
            elif state == "connected":
                data = {"version": row["version"], "confirmed": True}
                assert (await c.post(path + "revoke", json=data)).json() == {"result": "revoked"}
    probe.assert_awaited_once()
    assert await secrets_repo.read("zalo_oa") is None
    assert not external
