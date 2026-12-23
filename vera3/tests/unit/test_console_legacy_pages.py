"""Переезжают отдельные страницы. Протоколы, отчёты и доступ сохраняются."""
from __future__ import annotations

import httpx
import pytest
from dashboard.app import app
from dashboard.console.legacy_pages import RetiredPages, console_only
from dashboard.ui.shell import nav

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("path", "target"), [
    ("/", "summary"), ("/tasks", "tasks"), ("/events", "inbox"), ("/sources", "connectors"),
    ("/hub", "hub"), ("/approvals", "approvals"), ("/settings", "processing"),
    ("/graph", "summary"), ("/people", "agents-live"), ("/entities/duplicates", "summary"),
    ("/events/123", "event:123"), ("/events/9223372036854775808", "inbox"),
    ("/sources/gmail", "connectors"), ("/sources/gmail/panel", "connectors"),
    ("/tasks/main/DEMO-1", "task:main:DEMO-1"), ("/tasks/main/a%23b", "task:main:a%23b"),
    ("/tasks/bad%20room/demo", "tasks"),
])
async def test_bookmarks(monkeypatch, path, target):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example/")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=RetiredPages(app)),
                                 base_url="https://testserver") as client:
        response = await client.get(path + "?next=https://invalid.example&code=private")
        assert response.status_code == 303
        assert response.headers["location"] == "https://console.example/#" + target
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "no-store" in response.headers["cache-control"]
        assert not response.content and "set-cookie" not in response.headers


async def test_preserve_clients():
    async def original(scope, receive, send):
        assert scope["method"] == "POST" or not scope["path"].endswith("/tasks")
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=RetiredPages(original)),
                                 base_url="https://testserver") as client:
        for path in ("/login", "/console-sso", "/console/", "/console/auth/callback", "/api/tg_login",
                     "/mcp", "/hub/mcp", "/.well-known/oauth-authorization-server", "/room/oauth/consent",
                     "/api/gmail/oauth/callback", "/sources/gmail/connect", "/entities/7/avatar",
                     "/office/agents", "/office/guards", "/office/files", "/office/hourly",
                     "/office/hourly/mobile", "/office/hourly/detail/main/1", "/voice/commands/7",
                     "/voice/commands/7/audio.wav", "/api/graph", "/healthz"):
            assert (await client.get(path)).status_code == 204
        for path in ("/tasks", "/hub", "/api/logout", "/tasks/main/1/answer", "/office/files"):
            assert (await client.post(path)).status_code == 204


async def test_real_session_gates_and_rollback(monkeypatch):
    monkeypatch.setenv("CONSOLE_ONLY_HTML", "1")
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example")
    assert console_only()
    menu = nav("office")
    assert menu.count('href=') == 1 and "https://console.example/#summary" in menu
    assert 'action="/api/logout"' in menu
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=RetiredPages(app)),
                                 base_url="https://testserver") as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/console-sso?state=bad")).status_code == 400
        assert (await client.get("/console-sso?state=" + "a" * 64)).headers["location"] == "/login"
        assert (await client.get("/office/hourly")).headers["location"] == "/login"
        assert (await client.get("/office/hourly/mobile")).status_code == 401
        assert (await client.get("/office/agents")).status_code == 401
        assert (await client.get("/sources/gmail/connect")).status_code == 200
        assert (await client.get("/console/")).status_code == 200
    monkeypatch.setenv("CONSOLE_ONLY_HTML", "0")
    assert not console_only() and 'href="/tasks"' in nav("office")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://testserver") as client:
        assert (await client.get("/")).headers["location"] == "/login"
