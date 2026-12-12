"""Пульт в настоящем Chromium на 375/768/1280: те же данные и действия в обеих оболочках.

Без Chromium тест пропускается; `CONSOLE_E2E=1` (отдельный job CI) делает пропуск ошибкой.
Снимки экрана пишутся в `CONSOLE_SHOTS`, если переменная задана.
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn
from console_kit import FakeGuardStore, console_app, console_token, seed_tasks
from dashboard.console import session

playwright = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.asyncio
WIDTHS = {375: 740, 768: 1000, 1280: 800}


@pytest_asyncio.fixture
async def served(sqlite_db) -> AsyncIterator[str]:
    await seed_tasks()
    server = uvicorn.Server(uvicorn.Config(console_app(FakeGuardStore()), host="127.0.0.1",
                                           port=0, log_level="warning", lifespan="off"))
    running = asyncio.create_task(server.serve())
    while not server.started:
        if running.done():
            running.result()
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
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


async def open_console(browser, base: str, width: int):
    context = await browser.new_context(viewport={"width": width, "height": WIDTHS[width]})
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(),
                                "url": base}])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    await page.goto(f"{base}/console/")
    return page, problems


async def shot(page, name: str) -> None:
    if folder := os.environ.get("CONSOLE_SHOTS"):
        await page.screenshot(path=str(Path(folder) / f"{name}.png"))


async def no_sideways_scroll(page) -> bool:
    return await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("width", list(WIDTHS))
async def test_every_screen_and_an_owner_action(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    shell = ".window" if width >= 1024 else ".panel"
    await page.locator("[data-task='T-free']").wait_for()
    assert await page.locator(shell).count() == 1
    assert await page.locator("b:text('задача')").count() == 0
    await shot(page, f"{width}-queue")

    await page.get_by_role("button", name="Нужен я").click()
    await page.locator("[data-task='T-held']").click()
    card = page.locator("[data-window='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    await card.locator("[data-action='pause']").click()
    await card.get_by_label("Причина").fill("проверка пульта")
    await card.get_by_label("Причина").press("Enter")
    await card.locator("[data-action='resume']").wait_for()
    await card.get_by_label("Ответ").fill("my.zapleo.com")
    await card.get_by_role("button", name="Ответить").click()
    await card.get_by_text("my.zapleo.com").first.wait_for()
    await shot(page, f"{width}-task")
    if width < 1024:
        await page.get_by_role("button", name="Назад").click()
        await page.locator("[data-task='T-free']").or_(
            page.locator("[data-task='T-held']")).first.wait_for()
    else:
        await card.get_by_role("button", name="Закрыть").click()

    dock = page.locator("#dock")
    await dock.get_by_role("button", name="Исполнители").click()
    await page.get_by_text("Готовность и квоты появятся с этапом E1.").wait_for()
    await shot(page, f"{width}-executors")
    await dock.get_by_role("button", name="SLA").click()
    await page.get_by_text("захвачено / задач").wait_for()
    await shot(page, f"{width}-sla")

    await dock.get_by_role("button", name="Сайты").click()
    await page.get_by_text("Не подключено").wait_for()
    await shot(page, f"{width}-sites")

    await dock.get_by_role("button", name="Настройки").click()
    guard = page.locator("[data-guard='sla_watch']")
    await guard.get_by_label("Режим sla_watch").select_option("enforce")
    await guard.get_by_label("Почему меняем").fill("пора")
    await guard.get_by_role("button", name="Применить").click()
    await guard.get_by_text("enforce, версия 2").wait_for()
    await page.locator("[data-rollback='sla_watch:1']").click()
    await page.get_by_label("Почему откатываем").fill("рано")
    await page.get_by_role("button", name="Откатить").click()
    await guard.get_by_text("observe, версия 3").wait_for()
    await shot(page, f"{width}-settings")

    assert await no_sideways_scroll(page)
    assert problems == []


async def test_window_drags_and_keeps_its_place_and_logout_returns_to_login(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    window = page.locator("[data-window='queue']")
    await window.wait_for()
    before = await window.bounding_box()
    bar = await window.locator(".titlebar h2").bounding_box()
    await page.mouse.move(bar["x"] + 20, bar["y"] + 5)
    await page.mouse.down()
    await page.mouse.move(bar["x"] + 80, bar["y"] + 45)
    await page.mouse.up()
    moved = await window.bounding_box()
    assert moved["x"] > before["x"]
    await page.reload()
    await window.wait_for()
    assert (await window.bounding_box())["x"] == moved["x"]

    await page.locator("#dock").get_by_role("button", name="Выход").click()
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_sign_in_code_from_the_fragment_opens_the_console_once(served, chromium):
    code = session.issue_code(session.state_of("nonce-1"))
    requested: list[str] = []
    context = await chromium.new_context(viewport={"width": 375, "height": 740})
    await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "nonce-1", "url": served}])
    page = await context.new_page()
    page.on("request", lambda r: requested.append(r.url))
    await page.goto(f"{served}/console/auth/callback#code={code}")
    await page.locator("[data-task='T-free']").wait_for()
    assert page.url == f"{served}/console/"
    assert not any("code=" in url.split("#")[0] for url in requested)

    await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "nonce-1", "url": served}])
    await page.goto(f"{served}/console/auth/callback#code={code}")
    await page.get_by_text("Вход не подтверждён или устарел.").wait_for()
    assert code.split(".")[0] not in page.url
