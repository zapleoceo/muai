"""R3: удалённые страницы Веры и старого Офиса. Закладка уходит в пульт, служебное остаётся."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from dashboard.app import app
from dashboard.console.legacy_pages import SECTIONS, RetiredPages
from dashboard.ui.shell import nav

DASHBOARD = Path(__file__).resolve().parents[2] / "services" / "dashboard" / "src" / "dashboard"
STATIC = DASHBOARD / "console" / "static"

REDIRECTS = [
    ("/", "summary"), ("/tasks", "tasks"), ("/events", "vera-events"), ("/sources", "connectors"),
    ("/hub", "hub"), ("/approvals", "vera-approvals"), ("/settings", "processing"),
    ("/graph", "vera-people"), ("/entities/duplicates", "vera-dupes"),
    ("/search-ui", "vera-search"), ("/_progress", "vera-progress"),
    ("/events/123", "event:123"), ("/events/9223372036854775808", "vera-events"),
    ("/sources/gmail", "connectors"), ("/sources/gmail/panel", "connectors"),
    ("/tasks/main/DEMO-1", "task:main:DEMO-1"), ("/tasks/main/a%23b", "task:main:a%23b"),
    ("/tasks/bad%20room/demo", "tasks"),
    ("/office/hourly", "summary"), ("/office/hourly/detail/main/DEMO-1", "task:main:DEMO-1"),
    ("/office/hourly/mobile", "summary"), ("/office/hourly/mobile/main/DEMO-1", "task:main:DEMO-1"),
    ("/ui/chat/3", "summary"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "target"), REDIRECTS)
async def test_removed_page_redirects_to_its_console_section(monkeypatch, path, target):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example/")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://testserver") as client:
        response = await client.get(path + "?next=https://invalid.example&code=private")
        assert response.status_code == 303
        assert response.headers["location"] == "https://console.example/#" + target
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "no-store" in response.headers["cache-control"]
        assert not response.content and "set-cookie" not in response.headers


def test_approvals_goes_to_the_vera_section():
    assert SECTIONS["/approvals"] == "vera-approvals"


def _console_sections() -> set[str]:
    apps = (STATIC / "js" / "apps.js").read_text(encoding="utf-8")
    keys = set(re.findall(r'\["([a-z-]+)",\s*"', apps)) | set(re.findall(r'^\s{2}([a-z]+): \{', apps, re.M))
    return keys | {"summary", "home"}


def test_every_sections_value_is_a_real_console_section():
    """Каждое значение `SECTIONS` (включая разделы «Вера» из R2) есть в `apps.js`."""
    keys = _console_sections()
    assert all(target in keys for target in SECTIONS.values()), {
        path: target for path, target in SECTIONS.items() if target not in keys}
    assert {"vera-events", "vera-people", "vera-dupes", "vera-approvals", "vera-search",
            "vera-progress"} <= set(SECTIONS.values())


def test_every_redirect_in_the_table_targets_an_existing_section():
    keys = _console_sections()
    for path, target in REDIRECTS:
        if not target.startswith(("event:", "task:")):
            assert target in keys, f"{path} -> {target}: такого раздела нет в apps.js"


@pytest.mark.asyncio
async def test_journal_is_not_redirected_until_it_moves():
    """Экрана журнала в пульте нет: закладка не уходит в никуда, отдаётся прежняя страница."""
    assert "/journal" not in SECTIONS
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://testserver") as client:
        response = await client.get("/journal")
    assert response.status_code == 303 and response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_removed_pages_have_no_handlers_left():
    """Страницы удалены из кода: без перенаправления ответ 404, а не прежняя страница."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.router),
                                 base_url="https://testserver") as client:
        for method, path in (("GET", "/approvals"), ("GET", "/graph"),
                             ("POST", "/search-ui"), ("POST", "/control/settings"),
                             ("POST", "/tasks/main/1/answer"), ("POST", "/hub/upstream"),
                             ("GET", "/office/hourly"), ("GET", "/ui/chat/1")):
            assert (await client.request(method, path)).status_code in (404, 405), path


@pytest.mark.asyncio
async def test_graph_and_approval_api_keep_owner_gate():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://testserver") as client:
        for path in ("/api/graph", "/api/graph/entity/1", "/api/graph/entity/1/events",
                     "/api/graph/people/search"):
            assert (await client.get(path)).status_code == 401, path
        for path, body in (
            ("/api/approvals/decide", {"kind": "proposal", "id": 1, "approve": False}),
            ("/api/graph/merge/preview", {"a": 1, "b": 2}),
            ("/api/graph/merge/apply", {"keep_id": 1, "drop_id": 2}),
            ("/api/graph/move/preview", {"from_id": 1, "to_id": 2}),
            ("/api/graph/move/apply", {"from_id": 1, "to_id": 2, "rel_ids": [3]}),
        ):
            assert (await client.post(path, json=body)).status_code == 401, path


def _paths() -> set[str]:
    found: set[str] = set()
    for route in app.routes:
        inner = route.original_router.routes if hasattr(route, "original_router") else [route]
        found |= {getattr(r, "path", "") for r in inner}
    return found


def test_preserved_routes_still_exist():
    paths = _paths()
    for path in ("/login", "/healthz", "/api/tg_login", "/api/logout", "/console-sso",
                 "/api/telegram/start", "/api/telegram/verify", "/api/instagram/start",
                 "/api/instagram/verify", "/api/gmail/oauth/callback", "/sources/{key}/connect",
                 "/api/sources/{key}/disconnect", "/voice/commands/{command_id}",
                 "/room/oauth/consent", "/office/agents", "/office/guards", "/office/files",
                 "/journal", "/api/journal/undo", "/ui/vera.css", "/ui/vera.js"):
        assert path in paths, path


@pytest.mark.asyncio
async def test_preserve_clients_pass_through_the_redirect_layer():
    async def original(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=RetiredPages(original)),
                                 base_url="https://testserver") as client:
        for path in ("/login", "/console-sso", "/console/", "/console/auth/callback", "/api/tg_login",
                     "/mcp", "/hub/mcp", "/.well-known/oauth-authorization-server", "/room/oauth/consent",
                     "/api/gmail/oauth/callback", "/sources/gmail/connect", "/api/telegram/start",
                     "/api/instagram/start", "/office/agents", "/office/guards", "/office/files",
                     "/voice/commands/7", "/voice/commands/7/audio.wav", "/healthz"):
            assert (await client.get(path)).status_code == 204, path
        for path in ("/tasks", "/hub", "/api/logout", "/tasks/main/1/answer", "/office/files"):
            assert (await client.post(path)).status_code == 204, path


@pytest.mark.asyncio
async def test_service_pages_gates_and_menu(monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example")
    menu = nav("office")
    assert menu.count("href=") == 1 and "https://console.example/#summary" in menu
    assert 'action="/api/logout"' in menu
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://testserver") as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/console-sso?state=bad")).status_code == 400
        assert (await client.get("/console-sso?state=" + "a" * 64)).headers["location"] == "/login"
        assert (await client.get("/office/agents")).status_code == 401
        assert (await client.get("/sources/gmail/connect")).status_code == 200
        assert (await client.get("/console/")).status_code == 200
