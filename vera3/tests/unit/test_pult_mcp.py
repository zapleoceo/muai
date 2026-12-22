"""Owner bearer to signed transport to ordinary console APIs, using SQLite and ASGI."""
import json
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard.console import agent_prompts, pult_bridge, studio
from dashboard.console.mount import mount_console
from dashboard.console.pult_dispatch import PAGE, console_api
from dashboard.console.pult_operations import OPERATIONS
from fastapi import FastAPI
from test_mcp_auth import CODEX_TOKEN
from test_mcp_room_auth import (
    OWNER_TOKEN,
    ROOM_CLAUDE,
    _auth,
    _open_client,
    _rpc,
    _tool_names,
)
from vera_shared import pult_bridge as wire


@pytest.fixture
def signed(monkeypatch):
    monkeypatch.setenv("PULT_MCP_CLIENTS", "claude,claude-duet,hub/claude-duet")
    monkeypatch.setenv("PULT_MCP_KEY", secrets.token_hex(32))


def test_signed_window(signed, monkeypatch):
    calls = wire.SignedCalls()
    raw, sig = wire.encode_call("claude", {"kind": "catalog"})
    with pytest.raises(PermissionError):
        calls.accept(raw + b" ", sig)
    assert calls.accept(raw, sig) == ("claude", {"kind": "catalog"})
    with pytest.raises(PermissionError):
        calls.accept(raw, sig)
    raw, sig = wire.encode_call("claude", {})
    with monkeypatch.context() as patch:
        patch.setattr(wire.time, "time", lambda: json.loads(raw)["time"] + 31)
        with pytest.raises(PermissionError):
            calls.accept(raw, sig)
    with pytest.raises(ValueError):
        wire.encode_call("claude", {"body": {"access_token": "private"}})
    with pytest.raises(ValueError):
        wire.encode_call("claude", {"x": "a" * wire.MAX_BYTES})
    monkeypatch.delenv("PULT_MCP_KEY")
    with pytest.raises(PermissionError):
        wire.encode_call("claude", {})
    monkeypatch.delenv("PULT_MCP_CLIENTS")
    assert not wire.permitted("claude")


@pytest.fixture
def dashboard(signed, monkeypatch):
    # Use a separate public app so any session override leak is caught.
    app = FastAPI()
    mount_console(app)
    app.include_router(pult_bridge.router)
    real_key = secrets.token_hex(32)
    monkeypatch.setenv("PULT_MCP_KEY", real_key)
    monkeypatch.setenv("MCP_TOKENS", f"claude:{OWNER_TOKEN},other:{CODEX_TOKEN},hub:{CODEX_TOKEN}h")
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_CLAUDE}")

    async def send(self, request):
        assert str(request.url) == "http://dashboard:8000" + wire.PATH
        assert "authorization" not in request.headers and "cookie" not in request.headers
        assert real_key not in str(request.headers) + str(request.content)
        assert OWNER_TOKEN not in str(request.content)
        return await httpx.ASGITransport(app=app).handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return app


async def _tool(client, op="", *, name="pult_call", token=OWNER_TOKEN, hub="", **args):
    headers = {**_auth(token), "X-Vera-Hub-Agent": hub}
    rpc = _rpc("tools/call", {"name": name, "arguments": {"operation": op, **args}})
    return (await client.post("/mcp", json=rpc, headers=headers)).json()["result"]


@pytest.mark.asyncio
async def test_owner_and_room_isolation(dashboard, sqlite_db):
    async with _open_client() as c:
        assert {"pult_call", "pult_catalog"} <= await _tool_names(c, OWNER_TOKEN)
        assert not {"pult_call", "pult_catalog"} & await _tool_names(c, ROOM_CLAUDE)
        for token in (CODEX_TOKEN, ROOM_CLAUDE):
            assert (await _tool(c, "GET agents", token=token, hub="claude-duet"))["isError"]
        assert (await _tool(c, "GET agents", token=CODEX_TOKEN + "h"))["isError"]
        result = await _tool(c, name="pult_catalog", token=CODEX_TOKEN + "h",
                             hub="claude-duet", search="settings")
        assert "POST studio/settings/{key}" in result["structuredContent"]["operations"]
        assert (await _tool(c, "GET agents", body={"cookie": "private"}))["isError"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dashboard), base_url="http://t") as c:
        assert (await c.get("/console/api/agents")).status_code == 401
        assert (await c.post(wire.PATH, headers=_auth(OWNER_TOKEN), json={})).status_code == 403
        assert (await c.post(wire.PATH, headers={"X-Pult-Signature": "0"*64}, json={})).status_code == 403


@pytest.mark.asyncio
async def test_projects_settings_and_agent_edits(dashboard, sqlite_db, monkeypatch):
    async with _open_client() as c:
        async def call(op, **kwargs):
            return (await _tool(c, op, **kwargs))["structuredContent"]

        result = await call("GET office-projects")
        project = next(r for r in result["data"]["projects"] if r["rules"])
        scope = next(iter(project["rules"]))
        changes = {"path": {"key": project["key"]}, "query": {"scope": scope},
                       "body": {"description": "Edited", "area": "personal", "rev": 0,
                             "rules": "Instructions", "expected_rules": project["rules"][scope]}}
        assert (await call("PUT office-projects/{key}", **changes))["data"]["rev"] == 1
        assert (await call("PUT office-projects/{key}", **changes))["status"] == 409
        # The production control store uses PostgreSQL ANY and now().
        values = {s.key: s.default for s in studio.control.SETTINGS}
        setter = AsyncMock()
        monkeypatch.setattr(studio.control, "get_settings_values", AsyncMock(return_value=values))
        monkeypatch.setattr(studio.control, "set_control", setter)
        setting = (await call("GET studio/settings"))["data"][0]["key"]
        assert (await call("POST studio/settings/{key}", path={"key": setting}, body={"value": 1}))["ok"]
        assert (await call("POST studio/settings/{key}", path={"key": setting}, body={"value": -1}))["status"] == 422
        setter.assert_awaited_once_with(setting, "1")
        schema = await call("POST agents/prompts", name="pult_catalog")
        assert "expected_version" in schema["body"]["required"]
        saved = AsyncMock(return_value={"id": "test", "name": "Agent", "workflow": "work",
                                        "queue": None, "prompt": "Edited", "version": 3})
        monkeypatch.setattr(agent_prompts.agent_registry, "save_prompt", saved)
        assert (await call("POST agents/prompts", body={"id": "test", "project": "vera",
                                                        "expected_version": 2, "prompt": "Edited"}))["ok"]
        saved.assert_awaited_once_with("test", "Edited", 2)


@pytest.mark.asyncio
async def test_catalog_constraints_and_redaction(dashboard, sqlite_db, monkeypatch):
    assert OPERATIONS - console_api().entries.keys() <= {"GET studio/broker/overview"}
    async with _open_client() as c:
        for op, args in (
                ("POST vera/hub/upstream", {}), ("POST vera/hub/agent", {"body": {}}),
                ("GET http://other", {}), ("GET agents", {"query": {"target": "x"}}),
                ("POST studio/settings/{key}", {"path": {"key": "../admin"}}),
                ("POST studio/plans/{key}/{action}", {"path": {"key": "ok", "action": "run"}}),
                ("POST studio/settings/{key}", {"path": {"key": "ok"}, "offset": 2})):
            assert not (await _tool(c, op, **args))["structuredContent"]["ok"]
        fake = AsyncMock(return_value=[{"secret": "private", "name": "abc", "text": "s" * PAGE}])
        monkeypatch.setattr(studio.builder, "list_agent_defs", fake)
        page = (await _tool(c, "GET studio/agents"))["structuredContent"]
        assert "private" not in page["json_part"]
        last = (await _tool(c, "GET studio/agents", offset=page["next_offset"]))["structuredContent"]
        assert last["next_offset"] is None
        assert json.loads(page["json_part"] + last["json_part"])[0]["name"] == "abc"
        fake.side_effect = RuntimeError("private")
        result = await _tool(c, "GET studio/agents")
        assert not result["structuredContent"]["ok"] and "private" not in str(result)
