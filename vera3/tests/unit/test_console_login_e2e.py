"""Вход в пульт на my.zapleo.com в настоящем Chromium: виджет, CSP, публичный `/auth/tg` через nginx.

Перед приложением стоит прокладка, повторяющая `proxy_pass http://127.0.0.1:8003/console/;` из
infra/nginx/my.zapleo.com.conf: публичный путь получает префикс `/console`, Host не меняется.
Скрипт виджета подменён: он делает то же, что Telegram, то есть уводит браузер на `data-auth-url`
с подписанными полями. Без Chromium тест пропускается; `CONSOLE_E2E=1` делает пропуск ошибкой.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from collections.abc import AsyncIterator
from urllib.parse import urlencode

import pytest
import pytest_asyncio
import uvicorn
from console_kit import console_app
from dashboard import auth
from dashboard.console import session
from starlette.types import ASGIApp, Receive, Scope, Send

playwright = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.asyncio


class NginxMyZapleo:
    """`location / { proxy_pass http://127.0.0.1:8003/console/; }`: путь /x уходит как /console/x."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope = dict(scope, path="/console" + scope["path"], raw_path=b"/console" + scope["path"].encode())
        await self.app(scope, receive, send)


@pytest_asyncio.fixture
async def public(sqlite_db, monkeypatch) -> AsyncIterator[str]:
    server = uvicorn.Server(uvicorn.Config(NginxMyZapleo(console_app()), host="127.0.0.1", port=0,
                                           log_level="warning", lifespan="off",
                                           timeout_graceful_shutdown=5))
    running = asyncio.create_task(server.serve())
    while not server.started:
        if running.done():
            running.result()
        await asyncio.sleep(0.02)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    monkeypatch.setenv("CONSOLE_BASE_URL", base)
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "127.0.0.1")
    yield base
    server.should_exit = True
    await running


@pytest_asyncio.fixture
async def chromium() -> AsyncIterator:
    async with playwright.async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except playwright.Error as error:
            if os.environ.get("CONSOLE_E2E"):
                raise
            pytest.skip(f"Chromium не установлен: {error}")
        yield browser
        await browser.close()


def signed(user_id: int, *, valid: bool = True) -> dict[str, str]:
    fields = {"id": str(user_id), "first_name": "Owner", "auth_date": str(int(time.time()))}
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    key = hashlib.sha256(auth.BOT_TOKEN.encode()).digest()
    digest = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return {**fields, "hash": digest if valid else "0" * 64}


def widget_script(fields: dict[str, str]) -> str:
    """Что делает telegram-widget.js после согласия пользователя: уводит на data-auth-url."""
    return ("const u=new URL(document.currentScript.dataset.authUrl);"
            f"for(const [k,v] of Object.entries({json.dumps(fields)})) u.searchParams.set(k,v);"
            "location.href=u.href;")


async def log_in(chromium, base: str, fields: dict[str, str]):
    context = await chromium.new_context()
    seen_widget: list[str] = []

    async def telegram(route) -> None:
        seen_widget.append(route.request.url)
        await route.fulfill(status=200, content_type="application/javascript", body=widget_script(fields))

    await context.route("https://telegram.org/js/telegram-widget.js*", telegram)
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.set_default_timeout(11000)
    await page.goto(f"{base}/login", wait_until="domcontentloaded")
    await page.wait_for_load_state("load")
    return context, page, problems, seen_widget


async def test_widget_login_through_public_path_opens_console(public, chromium):
    fields = signed(auth.OWNER_ID)
    context, page, problems, widget = await log_in(chromium, public, fields)
    await page.wait_for_selector("body")
    await page.wait_for_function("location.pathname === '/' && !location.search")
    assert widget and not [p for p in problems if "Content Security Policy" in p]
    names = {c["name"] for c in await context.cookies()}
    assert session.CONSOLE_COOKIE in names and "vera3_console_tg" not in names
    reply = await context.request.get(f"{public}/api/activity")
    assert reply.status != 401
    # тот же адрес возврата ещё раз: открывается пульт по выданной сессии, а не ошибка
    again = await context.request.get(f"{public}/auth/tg?{urlencode({**fields, 'state': 'a' * 64})}", max_redirects=0)
    assert again.status == 303 and again.headers["location"] == "/" and "set-cookie" not in again.headers
    await context.close()


@pytest.mark.parametrize("fields", [signed(auth.OWNER_ID, valid=False), signed(auth.OWNER_ID + 1)],
                         ids=["bad-signature", "foreign-id"])
async def test_widget_login_is_refused(public, chromium, fields):
    context, page, _, _ = await log_in(chromium, public, fields)
    await page.wait_for_function("location.pathname === '/auth/tg'")
    assert "Вход не подтверждён" in await page.locator("main p").inner_text()
    assert session.CONSOLE_COOKIE not in {c["name"] for c in await context.cookies()}
    await context.close()


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("width", [375, 1280])
async def test_a_used_login_shows_a_page_with_a_way_back(public, chromium, width, theme, tmp_path):
    fields = signed(auth.OWNER_ID)
    first, *_ = await log_in(chromium, public, fields)
    await first.close()
    context, page, _, _ = await log_in(chromium, public, fields)
    await page.wait_for_function("location.pathname === '/auth/refused' && !location.search")
    await page.evaluate("dark => localStorage.setItem('vera-os.dark', dark)", str(theme == "dark").lower())
    await page.set_viewport_size({"width": width, "height": 740})
    await page.reload()
    assert auth.LOGIN_USED in await page.locator("main p").inner_text()
    look = await page.evaluate("""() => ({ dark: document.body.classList.contains('dark'),
        wide: document.documentElement.scrollWidth > innerWidth,
        logo: document.querySelector('main img').naturalWidth > 0,
        panel: getComputedStyle(document.querySelector('main')).backgroundColor })""")
    assert look["dark"] == (theme == "dark") and look["logo"] and not look["wide"]
    assert look["panel"] != "rgba(0, 0, 0, 0)"
    await page.screenshot(path=os.path.join(os.environ.get("LOGIN_SHOTS", tmp_path), f"{theme}-{width}.png"))
    assert await page.get_by_role("link", name="Войти ещё раз").evaluate("a => new URL(a.href).pathname") == "/login"
    await context.close()


async def test_empty_flag_rolls_back_to_dashboard_login(public, chromium, monkeypatch):
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "")
    context = await chromium.new_context()
    # без перехода по редиректу: наружу, на настоящий dima.veranda.my, тест не ходит
    hop = await context.request.get(f"{public}/login", max_redirects=0)
    assert hop.status == 303 and hop.headers["location"].startswith("https://dima.veranda.my/console-sso?state=")
    assert (await context.request.get(f"{public}/auth/tg?state={'a' * 64}")).status == 404
    await context.close()
