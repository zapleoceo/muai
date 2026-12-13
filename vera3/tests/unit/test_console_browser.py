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
from console_kit import console_app, console_token, seed_guard_hit, seed_tasks
from dashboard.console import session
from vera_shared.room import questions, tasks

playwright = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.asyncio
WIDTHS = {375: 740, 768: 1000, 1280: 800}


@pytest_asyncio.fixture
async def served(sqlite_db, monkeypatch) -> AsyncIterator[str]:
    await seed_tasks()
    await seed_guard_hit()
    server = uvicorn.Server(uvicorn.Config(console_app(), host="127.0.0.1",
                                           port=0, log_level="warning", lifespan="off",
                                           timeout_graceful_shutdown=5))
    running = asyncio.create_task(server.serve())
    while not server.started:
        if running.done():
            running.result()
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    # секрет меняется только с точного адреса пульта — здесь это адрес тестового сервера
    monkeypatch.setenv("CONSOLE_BASE_URL", f"http://127.0.0.1:{port}")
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
    # без анимации открытия: места и размеры окон меряются сразу, а не посреди scale(.985)
    context = await browser.new_context(viewport={"width": width, "height": WIDTHS[width]},
                                        reduced_motion="reduce")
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


async def from_more(page, width: int, title: str) -> None:
    """Разделы вне нижнего меню открываются из «Ещё»."""
    await page.locator("#dock").get_by_role("button", name="Ещё").click()
    await page.get_by_role("button", name=title).click()


@pytest.mark.parametrize("width", list(WIDTHS))
async def test_every_screen_and_an_owner_action(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    await page.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await page.get_by_text("Какой домен?").wait_for()
    assert await page.locator(".window").count() == 0
    assert await page.locator("b:text('задача')").count() == 0
    home = page.locator("[data-window='home']")
    await home.get_by_text("Задачи в аренде:").wait_for()
    # на карточке вопрос open и вопрос answered: ответить можно только на первый
    assert await home.get_by_role("button", name="Ответить").count() == 1
    assert await home.get_by_text("Какой порт?").count() == 0
    await shot(page, f"{width}-home")

    dock = page.locator("#dock")
    await dock.get_by_role("button", name="Задачи").click()
    board = page.locator("[data-window='tasks'] .board")
    await board.wait_for()
    assert await board.locator("[data-column]").evaluate_all(
        "cols => cols.map(c => c.dataset.column)") == ["me", "new", "work", "stuck", "done"]
    assert await board.locator("[data-column='me'] [data-task='T-held']").count() == 1
    assert await board.locator("[data-column='new'] [data-task='T-free']").count() == 1
    assert await board.locator("[data-column='me'] .count").inner_text() == "1"
    assert await board.locator("[data-column='done'] .kempty").count() == 1
    await shot(page, f"{width}-tasks")
    await page.locator("[data-task='T-held']").click()
    card = page.locator("[data-window='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    assert await card.get_by_role("button", name="Ответить").count() == 1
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
        await page.locator("[data-task='T-free']").wait_for()
    else:
        await card.get_by_role("button", name="Закрыть").click()

    await dock.get_by_role("button", name="Исполнители").click()
    await page.locator("[data-agent='claude']").wait_for()
    await shot(page, f"{width}-executors")

    await from_more(page, width, "Скорость захвата")
    await page.get_by_role("heading", name="Цель выполнена", exact=False).or_(
        page.get_by_role("heading", name="Пока нечего считать")).first.wait_for()
    await shot(page, f"{width}-sla")

    await from_more(page, width, "Сайты")
    await page.get_by_text("Cloudflare не подключён").wait_for()
    connect = page.locator("[data-window='sites'] form[data-cloudflare='connect']")
    field = connect.get_by_label("Токен Cloudflare")
    assert await field.get_attribute("type") == "password"
    await field.fill("not a token!")
    await connect.get_by_role("button", name="Подключить").click()
    await connect.get_by_text("не похоже на токен").wait_for()
    assert await field.input_value() == ""
    # отказ 422 здесь ожидаемый: браузер сам пишет его в консоль
    problems[:] = [p for p in problems if "status of 422" not in p]
    await shot(page, f"{width}-sites")

    await from_more(page, width, "Настройки")
    await page.locator("[data-hit='money_and_secrets']").wait_for()
    guard = page.locator("[data-guard='protected_branch']")
    choice = guard.get_by_label("Режим protected_branch")
    assert await choice.locator("option[value='enforce']").is_disabled()
    await choice.select_option("off")
    await guard.get_by_label("Почему меняем").fill("пора")
    await guard.get_by_role("button", name="Применить").click()
    await guard.locator("p.faint", has_text="пора").wait_for()
    assert await choice.input_value() == "off"
    await page.locator("[data-rollback='protected_branch:1']").click()
    await page.get_by_label("Почему откатываем").fill("рано")
    await page.get_by_role("button", name="Откатить").click()
    await guard.locator("p.faint", has_text="рано").wait_for()
    assert await choice.input_value() == "observe"
    await shot(page, f"{width}-settings")

    assert await no_sideways_scroll(page)
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_kanban_area_switch_filters_and_remembers(served, chromium, width):
    await tasks.claim(room="main", task_id="T-work", agent="codex", lease_seconds=60,
                      title="Рабочая задача", paths=["D:/Projects/SintOS/api"])
    await tasks.release(room="main", task_id="T-work", agent="codex", fencing_token=1,
                        status="open")
    page, problems = await open_console(chromium, served, width)
    await page.locator("#dock").get_by_role("button", name="Задачи").click()
    board = page.locator("[data-window='tasks'] .board")
    await board.locator("[data-task='T-work']").wait_for()
    switch = page.get_by_role("group", name="Область")
    await switch.get_by_role("button", name="Работа").click()
    await board.locator("[data-task='T-held']").wait_for(state="detached")
    assert await board.locator("[data-task]").evaluate_all(
        "cards => cards.map(c => c.dataset.task)") == ["T-work"]
    assert await board.locator("[data-column='me'] .kempty").count() == 1
    await page.reload()
    await page.locator("#dock").get_by_role("button", name="Задачи").click()
    await board.locator("[data-task='T-work']").wait_for()
    assert await switch.get_by_role("button", name="Работа").get_attribute("aria-pressed") == "true"
    await switch.get_by_role("button", name="Личное").click()
    await board.locator("[data-task='T-held']").wait_for()
    assert await board.locator("[data-task='T-work']").count() == 0
    await switch.get_by_role("button", name="Все").click()
    await board.locator("[data-task='T-work']").click()
    await page.locator("[data-window='task:main:T-work']").get_by_text("Рабочая задача").first.wait_for()
    assert await no_sideways_scroll(page)
    assert problems == []


async def test_answer_on_home_clears_the_question(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    home = page.locator("[data-window='home']")
    await home.get_by_label("Ответ").fill("my.zapleo.com")
    await home.get_by_role("button", name="Ответить").click()
    await home.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    assert problems == []


async def test_window_drags_and_keeps_its_place_and_logout_returns_to_login(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    await page.locator("#dock").get_by_role("button", name="Задачи").click()
    window = page.locator("[data-window='tasks']")
    await window.wait_for()
    before = await window.bounding_box()
    bar = await window.locator(".titlebar h2").bounding_box()
    await page.mouse.move(bar["x"] + 20, bar["y"] + 5)
    await page.mouse.down()
    await page.mouse.move(bar["x"] - 80, bar["y"] + 45)
    await page.mouse.up()
    moved = await window.bounding_box()
    assert moved["x"] < before["x"]
    await page.reload()
    await page.locator("#dock").get_by_role("button", name="Задачи").click()
    await window.wait_for()
    assert abs((await window.bounding_box())["x"] - moved["x"]) < 1

    await from_more(page, 1280, "Выйти")
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_sign_out_closes_the_stream_here_and_in_other_tabs(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    other = await page.context.new_page()
    await other.goto(f"{served}/console/")
    for tab in (page, other):
        await tab.wait_for_function("document.documentElement.dataset.live === 'online'")
    await from_more(page, 1280, "Выйти")
    # другая вкладка узнаёт о выходе сама, без действий пользователя
    for tab in (page, other):
        await tab.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_sign_in_code_from_the_fragment_opens_the_console_once(served, chromium):
    code = session.issue_code(session.state_of("nonce-1"))
    requested: list[str] = []
    context = await chromium.new_context(viewport={"width": 375, "height": 740},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "nonce-1", "url": served}])
    page = await context.new_page()
    page.on("request", lambda r: requested.append(r.url))
    await page.goto(f"{served}/console/auth/callback#code={code}")
    await page.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    assert page.url.split("#")[0] == f"{served}/console/"
    assert "code=" not in page.url
    assert not any("code=" in url.split("#")[0] for url in requested)

    await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "nonce-1", "url": served}])
    await page.goto(f"{served}/console/auth/callback#code={code}")
    await page.get_by_text("Вход не подтверждён или устарел.").wait_for()
    assert code.split(".")[0] not in page.url


async def test_screens_update_live_without_reload_and_keep_typed_answer(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    home = page.locator("[data-window='home']")
    await page.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await page.locator("[data-live-status][data-state='online']").wait_for()
    assert await page.locator("[data-live-status]").get_attribute("title") == "на связи"
    await page.evaluate("window.__marker = 1")
    await home.get_by_label("Ответ").fill("my.zap")
    await page.locator("#dock").get_by_role("button", name="Задачи").click()
    window = page.locator("[data-window='tasks']")
    await window.locator("[data-task='T-free']").wait_for()

    await tasks.claim(room="main", task_id="T-live", agent="codex", lease_seconds=900,
                      title="Живая задача")
    await window.locator("[data-task='T-live']").wait_for(timeout=15000)
    assert await home.get_by_label("Ответ").input_value() == "my.zap"

    await home.get_by_label("Ответ").fill("")
    await window.get_by_role("button", name="Закрыть").click()
    asked = [q for q in await questions.questions_of("main", "T-held") if q["status"] == "open"]
    await questions.answer(room="main", task_id="T-held", qid=asked[0]["qid"], text="с сервера")
    await home.get_by_role("heading", name="Ничего не ждёт тебя").wait_for(timeout=15000)
    assert await page.evaluate("window.__marker") == 1
    assert problems == []
