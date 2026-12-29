"""Exercise the real MCP SDK transport with local SQLite and no external upstream."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.department import (
    adapters,
    document_repo,
    factories,
    mcp,
    public_releases,
)
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from mcp.client import Client

pytestmark = pytest.mark.asyncio
URL = "/console/api/department/documents/"
DOC = {"id": "guide", "rev": 0, "title": "Инструкции", "text": "Текст 1"}
SCOPE = {"allowed": ["knowledge.read", "knowledge.save"], "document_ids": ["guide"]}


async def test_tools_list_and_call():
    all_tools = {t["id"]: t for s in factories.catalog() for t in s["tools"]}
    endpoint = mcp.server("a", document_ids=[], allowed=[*all_tools, "nonexistent"])
    async with Client(endpoint) as sdk:
        result = (await sdk.list_tools()).model_dump(mode="json", by_alias=True)
        assert {tool["name"] for tool in result["tools"]} == set(all_tools)
        for tool in result["tools"]:
            expected = all_tools[tool["name"]]
            assert tool["inputSchema"] == expected["schema"]
            assert tool["annotations"]["readOnlyHint"] is not expected["write"]
    granted = ["knowledge.read"]
    endpoint = mcp.server("b", document_ids=[], allowed=granted)
    granted.append("knowledge.save")
    async with Client(endpoint) as sdk:
        assert [t.name for t in (await sdk.list_tools()).tools] == ["knowledge.read"]
        for name, args, status in [
            ("unknown", {}, 403), ("knowledge.save", DOC, 403),
            ("knowledge.read", {"id": DOC["id"]}, 403),
            ("knowledge.read", {"id": DOC["id"], "document_ids": ["guide"]}, 422),
            ("knowledge.read", {}, 422),
        ]:
            result = await sdk.call_tool(name, args)
            assert result.is_error and result.structured_content == {"status": status}


async def test_editor_release_notes_reads_only_published_public_releases(monkeypatch):
    calls = []

    def github(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=[
            {"draft": True, "tag_name": "draft", "published_at": "2026-12-28T00:00:00Z"},
            {"draft": False, "tag_name": "stable/v2", "published_at": "2026-12-28T00:00:00Z",
             "name": "Release 2", "body": "Changes", "html_url": "https://example.test/ignored"},
        ])

    client_class = httpx.AsyncClient
    monkeypatch.setattr(public_releases.httpx, "AsyncClient",
                        lambda **kwargs: client_class(transport=httpx.MockTransport(github), **kwargs))
    tool, args = "editor.release_notes", {"repository": "org/project", "limit": 2}
    with pytest.raises(HTTPException) as denied:
        await mcp.call(tool, args, "release-notes", allowed=[], document_ids=[])
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as invalid:
        await mcp.call(tool, {**args, "repository": "https://example.test/a"}, "release-notes",
                       allowed=[tool], document_ids=[])
    assert invalid.value.status_code == 422
    result = await mcp.call(tool, args, "release-notes", allowed=[tool], document_ids=[])
    assert result == {"items": [{"tag": "stable/v2", "published_at": "2026-12-28T00:00:00Z",
                                  "title": "Release 2", "summary": "Changes",
                                  "url": "https://github.com/org/project/releases/tag/stable%2Fv2"}]}
    request, = calls
    assert request.url == "https://api.github.com/repos/org/project/releases?per_page=2"
    assert "authorization" not in request.headers


async def test_mcp_and_owner_share_revision_history(sqlite_db):
    app = console_app()
    path = URL + DOC["id"]
    history = path + "/history"
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(history)).status_code == 401
    async with client(app) as owner:
        assert (await owner.get(history)).status_code == 404
        first = await mcp.call("knowledge.save", DOC, "create", **SCOPE)
        assert first["rev"] == 1
        assert first == await mcp.call("knowledge.save", DOC, "create", **SCOPE)
        assert (await owner.get(history)).json() == [first]
        second = (await owner.post(path, json={
            "title": "Новое название", "text": "Текст 2", "rev": 1,
        })).json()
        assert second["rev"] == 2
        with pytest.raises(HTTPException) as conflict:
            await mcp.call("knowledge.save", DOC, "create", **SCOPE)
        assert conflict.value.status_code == 409
        third = await mcp.call("knowledge.save", {**DOC, "rev": 2, "text": "3"}, "edit", **SCOPE)
        assert third["rev"] == 3
        async with Client(mcp.server("read", **SCOPE)) as sdk:
            result = await sdk.call_tool("knowledge.read", {"id": DOC["id"]})
            assert not result.is_error and result.structured_content == third
            assert json.loads(result.content[0].text) == third
        assert (await owner.get(history)).json() == [third, second, first]
        assert (await owner.get(URL.rstrip("/"))).json() == [third]
        assert "digest" not in (await owner.get(history)).text


async def test_legacy_revisions_and_atomic_rollback(sqlite_db, monkeypatch):
    key = "x" * 128
    original = await st.edit("document", key, 0, {"text": "Legacy", "title": "Old"})
    path = URL + key
    async with client(console_app()) as owner:
        body = {"rev": 1, "title": "New", "text": "Updated"}
        with monkeypatch.context() as patch:
            patch.setattr(document_repo, "archive", AsyncMock(side_effect=RuntimeError("rollback")))
            with pytest.raises(RuntimeError, match="rollback"):
                await owner.post(path, json=body)
        assert await st.require("document", key) == original
        latest = (await owner.post(path, json=body)).json()
        assert (await owner.get(path + "/history")).json() == [latest, original]


async def test_mcp_office_receipt_and_grants(sqlite_db):
    args = {"project": "Office", "priority": 2, "title": "Тест", "goal": "Получить результат"}
    scope = {"allowed": ["office.create_task"], "document_ids": []}
    result = await mcp.call("office.create_task", args, "one", **scope)
    replay = await mcp.call("office.create_task", args, "one", **scope)
    assert result["created"] and not replay["created"]
    assert result["task_id"] == replay["task_id"]
    assert result["task_id"].startswith(adapters.TASK_PREFIX)
    with pytest.raises(HTTPException) as denied:
        await mcp.call("office.create_task", args, "two", allowed=[], document_ids=[])
    assert denied.value.status_code == 403


async def test_unexpected_adapter_errors_do_not_leak(monkeypatch):
    monkeypatch.setattr(factories, "execute", AsyncMock(side_effect=RuntimeError("private")))
    with pytest.raises(HTTPException) as failure:
        await mcp.call("knowledge.read", {"id": "guide"}, "test", **SCOPE)
    assert failure.value.status_code == 502 and "private" not in str(failure.value)


@pytest.mark.parametrize("tool", ["editor.public_search", "editor.cover", "editor.text_photo"])
async def test_new_editor_tools_require_separate_grants(tool: str) -> None:
    with pytest.raises(HTTPException) as denied:
        await mcp.call(tool, {}, "weekly", allowed=["editor.release_notes"], document_ids=[])
    assert denied.value.status_code == 403
