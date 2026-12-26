"""PLT-17/19: одна middleware (`console.headers.SecurityHeaders`) ставит заголовки защиты на все ответы приложения.

Пульт — строгая CSP `pages.SECURITY_HEADERS`; старые страницы (вход, подключение источников, Офис) — своё правило
`legacy_headers`: их встроенные скрипты, виджет telegram.org и отправка форм с переходом в Пульт продолжают работать.
Личное не кэшируется, общая статика старых страниц хранится как прежде, политика самого маршрута не перезаписывается.
"""
from __future__ import annotations

import re

import httpx
import pytest
from dashboard.app import app
from dashboard.console.headers import SecurityHeaders, legacy_headers
from dashboard.console.pages import SECURITY_HEADERS

pytestmark = pytest.mark.asyncio
BASE = "https://testserver"


def _client(application=app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=BASE)


def _sources(csp: str, directive: str) -> list[str]:
    found = re.search(rf"(?:^|;)\s*{directive}\s+([^;]+)", csp)
    return found[1].split() if found else []


async def test_old_pages_get_their_own_policy_and_are_not_cached(monkeypatch):
    monkeypatch.delenv("CONSOLE_LOGIN_HOSTS", raising=False)
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example")
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dash.example")
    async with _client() as c:
        replies = [await c.get("/login"), await c.get("/api/slack/start"), await c.get("/office/agents"),
                   await c.get("/healthz"), await c.get("/api/logout-all")]
    for reply in replies:
        csp = reply.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp and "base-uri 'none'" in csp, reply.url
        assert reply.headers["x-content-type-options"] == "nosniff", reply.url
        assert "no-store" in reply.headers["cache-control"], reply.url
        assert reply.headers["referrer-policy"] in ("same-origin", "no-referrer"), reply.url
    csp = replies[0].headers["content-security-policy"]
    # форма выхода и отключения источника кончается адресом Пульта: без него браузер молча блокирует отправку
    assert _sources(csp, "form-action") == ["'self'", "https://dash.example", "https://console.example"]


async def test_login_page_scripts_are_allowed_by_its_policy(monkeypatch):
    """Внешний скрипт виджета и встроенный `style=` страницы входа разрешены ровно её правилом."""
    monkeypatch.delenv("CONSOLE_LOGIN_HOSTS", raising=False)
    async with _client() as c:
        page = await c.get("/login")
    assert page.status_code == 200
    csp = page.headers["content-security-policy"]
    scripts = _sources(csp, "script-src")
    for host in re.findall(r'<script[^>]+src="(https://[^/"]+)', page.text):
        assert host in scripts, host
    assert "https://oauth.telegram.org" in _sources(csp, "frame-src")
    assert "'unsafe-inline'" in _sources(csp, "style-src") and 'style="' in page.text


async def test_console_keeps_the_strict_policy():
    async with _client() as c:
        shell = await c.get("/console/")
        api = await c.get("/console/api/queue")
    for reply in (shell, api):
        assert reply.headers["content-security-policy"] == SECURITY_HEADERS["Content-Security-Policy"]
        assert "'unsafe-inline'" not in reply.headers["content-security-policy"]
        assert reply.headers["cache-control"] == "no-store" and reply.headers["referrer-policy"] == "no-referrer"
        assert reply.headers["x-content-type-options"] == "nosniff"


async def test_shared_assets_keep_their_cache_and_private_marks_stay():
    async with _client() as c:
        css = await c.get("/ui/vera.css")
        icon = await c.get("/favicon.svg")
    assert css.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert icon.headers["cache-control"] == "public, max-age=86400"
    assert css.headers["x-content-type-options"] == "nosniff"


def _answering(headers: list[tuple[bytes, bytes]]):
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"ok"})
    return inner


@pytest.mark.parametrize(("path", "cache"), [
    ("/sources/x/connect", "no-store"), ("/office/files", "private, no-store"), ("/console/login", "no-store")])
async def test_route_policy_is_kept_and_personal_answers_are_never_cached(path, cache):
    own = [(b"content-security-policy", b"default-src 'none'"), (b"referrer-policy", b"same-origin")]
    stored = b"private, no-store" if "files" in path else b"public, max-age=600"
    async with _client(SecurityHeaders(_answering([*own, (b"cache-control", stored)]))) as c:
        reply = await c.get(path)
    assert reply.headers["content-security-policy"] == "default-src 'none'"
    assert reply.headers["cache-control"] == cache
    assert reply.headers["x-content-type-options"] == "nosniff"


async def test_bad_base_url_never_reaches_the_header(monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://evil.example; script-src *")
    monkeypatch.setenv("DASHBOARD_BASE_URL", "javascript:alert(1)")
    csp = legacy_headers()["Content-Security-Policy"]
    assert _sources(csp, "form-action") == ["'self'"] and "evil" not in csp and "javascript" not in csp
