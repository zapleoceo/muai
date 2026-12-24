"""No console session, token reuse, agent override or cached discovery grants Sniffer reads."""
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import sniffer_connectors as bridge

pytestmark = pytest.mark.asyncio
BASE = "/console/api/sniffer-connectors/"
KEY = "test" * 10
AUTH = {"Authorization": "Bearer " + KEY}


async def test_only_separate_service_credential(monkeypatch, sqlite_db):
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(bridge.agent_tools, "list_tools", listing)
    monkeypatch.delenv("SNIFFER_CONNECTOR_KEY", raising=False)
    monkeypatch.setenv("SNIFFER_OWNER_HUB_TOKEN", "x" * 40)
    async with client(console_app()) as browser:
        assert (await browser.post(BASE + "tools", headers=AUTH, json={})).status_code == 401
        monkeypatch.setenv("SNIFFER_CONNECTOR_KEY", KEY)
        assert (await browser.post(BASE + "tools", json={})).status_code == 401
        wrong = {"Authorization": "Bearer " + "x" * 40}
        assert (await browser.post(BASE + "tools", headers=wrong, json={})).status_code == 401
        assert (await browser.post(BASE + "tools", headers=AUTH, json={"subject": "other"})).status_code == 422
    listing.assert_not_awaited()


async def test_server_subject_and_live_withdrawal(monkeypatch, sqlite_db):
    name = "vera__test__search"
    listing = AsyncMock(return_value=[{"name": name}])
    call = AsyncMock(side_effect=[{"content": [], "isError": False}, {"content": [], "isError": True}])
    monkeypatch.setattr(bridge.agent_tools, "list_tools", listing)
    monkeypatch.setattr(bridge.agent_tools, "call_tool", call)
    monkeypatch.setenv("SNIFFER_CONNECTOR_KEY", KEY)
    async with client(console_app(), signed_in=False) as service:
        result = await service.post(BASE + "tools", headers=AUTH, json={})
        assert result.json() == {"tools": [{"name": name}]}
        assert result.headers["cache-control"] == "no-store"
        listing.assert_awaited_once_with("tool:sniffer:sniffer")
        payload = {"name": name, "arguments": {"q": "test"}}
        for body in ({**payload, "subject": "tool:vera:other"}, {**payload, "name": "bad tool"}, {}):
            assert (await service.post(BASE + "call", headers=AUTH, json=body)).status_code == 422
        assert (await service.post(BASE + "call", headers=AUTH, content=b"x" * 16385)).status_code == 413
        for rejected in (False, True):
            response = await service.post(BASE + "call", headers=AUTH, json=payload)
            assert response.json()["isError"] is rejected
        assert call.await_count == 2
        call.assert_awaited_with("tool:sniffer:sniffer", **payload)
