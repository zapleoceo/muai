"""Пульт в настоящем Chromium на 375/768/1280: те же данные и действия в обеих оболочках.

Без Chromium тест пропускается; `CONSOLE_E2E=1` (отдельный job CI) делает пропуск ошибкой.
Снимки экрана пишутся в `CONSOLE_SHOTS`, если переменная задана.
"""
from __future__ import annotations

import asyncio
import os
import re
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


async def open_console(browser, base: str, width: int, fragment: str = ""):
    # без анимации открытия: размеры и места окон меряются сразу, а не посреди scale(.985)
    context = await browser.new_context(viewport={"width": width, "height": WIDTHS[width]},
                                        reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(),
                                "url": base}])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    await page.goto(f"{base}/console/{fragment}")
    return page, problems


async def shot(page, name: str) -> None:
    if folder := os.environ.get("CONSOLE_SHOTS"):
        await page.screenshot(path=str(Path(folder) / f"{name}.png"))


async def no_sideways_scroll(page) -> bool:
    return await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def open_app(page, width: int, app: str) -> None:
    """Стол: двойной щелчок по значку; телефон: «Домой» и касание значка."""
    if width >= 1024:
        await page.locator(f".desktop [data-launch='{app}']").dblclick()
    else:
        await page.locator("#taskbar").get_by_role("button", name="Домой").click()
        await page.locator(f"[data-screen='home'] [data-launch='{app}']").click()
    await page.locator(f"[data-window='{app}']").wait_for()


@pytest.mark.parametrize("width", list(WIDTHS))
async def test_every_screen_and_an_owner_action(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await summary.get_by_text("Какой домен?").wait_for()
    # сводка — окно на столе и полноэкранное приложение на телефоне, а не сам стол
    assert await page.locator(".window").count() == (1 if width >= 1024 else 0)
    assert await page.locator("b:text('задача')").count() == 0
    await summary.get_by_text("Задачи в аренде:").wait_for()
    # на карточке вопрос open и вопрос answered: ответить можно только на первый
    assert await summary.get_by_role("button", name="Ответить").count() == 1
    assert await summary.get_by_text("Какой порт?").count() == 0
    await shot(page, f"{width}-home")

    await open_app(page, width, "tasks")
    board = page.locator("[data-window='tasks'] .board")
    await board.wait_for()
    assert await board.locator("[data-column]").evaluate_all(
        "cols => cols.map(c => c.dataset.column)") == ["me", "new", "work", "stuck", "done"]
    assert await board.locator("[data-column='me'] [data-task='T-held']").count() == 1
    assert await board.locator("[data-column='new'] [data-task='T-free']").count() == 1
    assert await board.locator("[data-column='me'] .count").inner_text() == "1"
    assert await board.locator("[data-column='done'] .kempty").count() == 1
    await shot(page, f"{width}-tasks")
    await page.locator("[data-window='tasks'] [data-task='T-held']").click()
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
        await card.get_by_role("button", name="Назад").click()
        await page.locator("[data-window='tasks'] [data-task='T-free']").wait_for()
    else:
        await card.get_by_role("button", name="Закрыть", exact=True).click()
    assert await card.count() == (0 if width >= 1024 else 1)

    await open_app(page, width, "executors")
    await page.locator("[data-agent='claude']").wait_for()
    await shot(page, f"{width}-executors")

    await open_app(page, width, "sla")
    await page.get_by_role("heading", name="Цель выполнена", exact=False).or_(
        page.get_by_role("heading", name="Пока нечего считать")).first.wait_for()
    await shot(page, f"{width}-sla")

    await open_app(page, width, "sites")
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

    await open_app(page, width, "settings")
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
    await open_app(page, width, "tasks")
    board = page.locator("[data-window='tasks'] .board")
    await board.locator("[data-task='T-work']").wait_for()
    switch = page.locator("[data-window='tasks']").get_by_role("group", name="Область")
    await switch.get_by_role("button", name="Работа").click()
    await board.locator("[data-task='T-held']").wait_for(state="detached")
    assert await board.locator("[data-task]").evaluate_all(
        "cards => cards.map(c => c.dataset.task)") == ["T-work"]
    assert await board.locator("[data-column='me'] .kempty").count() == 1
    await page.reload()
    await open_app(page, width, "tasks")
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


@pytest.mark.parametrize("width", [375, 1280])
async def test_summary_area_switch_is_shared_with_the_board(served, chromium, width):
    await tasks.claim(room="main", task_id="T-work", agent="codex", lease_seconds=60,
                      title="Рабочая задача", paths=["D:/Projects/SintOS/api"])
    await tasks.release(room="main", task_id="T-work", agent="codex", fencing_token=1,
                        status="open")
    page, problems = await open_console(chromium, served, width)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    switch = summary.get_by_role("group", name="Область")
    # вопрос T-held — личная задача: в «Работе» его нет, цифры — только рабочих задач
    await switch.get_by_role("button", name="Работа").click()
    await summary.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    await summary.locator("[data-area-note]").wait_for()
    assert await switch.get_by_role("button", name="Работа").get_attribute("aria-pressed") == "true"
    await open_app(page, width, "tasks")
    board = page.locator("[data-window='tasks'] .board")
    await board.locator("[data-task='T-work']").wait_for()
    assert await board.locator("[data-task]").evaluate_all(
        "cards => cards.map(c => c.dataset.task)") == ["T-work"]
    await page.reload()
    summary_again = page.locator("[data-window='summary']")
    if width < 1024:
        await open_app(page, width, "summary")
    else:
        # после перезагрузки сверху окно «Задачи»: поднять сводку кнопкой панели задач
        await page.locator("#taskbar [data-window-button='summary']").click()
    await summary_again.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    await summary_again.get_by_role("group", name="Область").get_by_role("button", name="Все").click()
    await summary_again.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    assert await summary_again.locator("[data-area-note]").count() == 0
    assert problems == []


async def test_closed_today_matches_between_summary_and_board(served, chromium):
    for task_id, paths in (("C-1", None), ("C-2", None), ("C-W", ["D:/Projects/SintOS/api"])):
        await tasks.claim(room="main", task_id=task_id, agent="codex", lease_seconds=60,
                          title=task_id, paths=paths)
        await tasks.release(room="main", task_id=task_id, agent="codex", fencing_token=1,
                            status="done")
    page, problems = await open_console(chromium, served, 1280)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await open_app(page, 1280, "tasks")
    board = page.locator("[data-window='tasks'] .board")
    for area, closed in (("all", "3"), ("work", "1"), ("personal", "2")):
        # окно «Задачи» может лежать поверх сводки: щелчок событием, без мыши
        await summary.locator(f"[role='group'] [data-area='{area}']").dispatch_event("click")
        await board.locator("[data-column='done'] .count").filter(has_text=closed).wait_for()
        # сводка и доска перерисовываются независимо: ждём обе
        await summary.locator("[data-figure='закрыто за 24 ч'] b").filter(
            has_text=re.compile(f"^{closed}$")).wait_for()
    await summary.locator("[role='group'] [data-area='all']").dispatch_event("click")
    assert problems == []


async def test_done_column_shows_the_full_count_and_how_many_are_listed(served, chromium,
                                                                        monkeypatch):
    from dashboard.console import queue_view

    monkeypatch.setattr(queue_view, "DONE_LIMIT", 2)
    for n in range(3):
        await tasks.claim(room="main", task_id=f"P-{n}", agent="codex", lease_seconds=60, title=f"P-{n}")
        await tasks.release(room="main", task_id=f"P-{n}", agent="codex", fencing_token=1, status="done")
    for n in range(2):
        await tasks.claim(room="main", task_id=f"W-{n}", agent="codex", lease_seconds=60,
                          title=f"W-{n}", paths=["D:/Projects/SintOS/api"])
        await tasks.release(room="main", task_id=f"W-{n}", agent="codex", fencing_token=1, status="done")
    page, problems = await open_console(chromium, served, 1280)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await open_app(page, 1280, "tasks")
    done = page.locator("[data-window='tasks'] [data-column='done']")
    for area, total in (("all", 5), ("work", 2), ("personal", 3)):
        await summary.locator(f"[role='group'] [data-area='{area}']").dispatch_event("click")
        await done.locator(".count").filter(has_text=str(total)).wait_for()
        await summary.locator("[data-figure='закрыто за 24 ч'] b").filter(
            has_text=re.compile(f"^{total}$")).wait_for()
        listed = await done.locator("[data-task]").count()
        note = done.locator("[data-shown]")
        if listed < total:
            assert await note.inner_text() == f"показано {listed} из {total}"
        else:
            assert await note.count() == 0
    assert "Готово за 24 ч" in await done.locator("h2").inner_text()
    await summary.locator("[role='group'] [data-area='all']").dispatch_event("click")
    assert problems == []


async def test_answer_in_the_summary_clears_the_question(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_label("Ответ").fill("my.zapleo.com")
    await summary.get_by_role("button", name="Ответить").click()
    await summary.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    assert problems == []


async def test_desktop_icons_open_windows_that_minimize_maximize_and_remember(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    desk = page.locator(".desktop")
    for app in ["summary", "tasks", "executors", "sla", "sites", "settings"]:
        assert await desk.locator(f"[data-launch='{app}']").count() == 1
    assert await page.locator("#taskbar").get_by_role("button", name="Ещё").count() == 0

    # щелчок выделяет, двойной щелчок открывает
    icon = desk.locator("[data-launch='tasks']")
    await icon.click()
    assert "selected" in (await icon.get_attribute("class"))
    assert await page.locator("[data-window='tasks']").count() == 0
    await icon.dblclick()
    window = page.locator("[data-window='tasks']")
    await window.wait_for()
    button = page.locator("#taskbar [data-window-button='tasks']")
    assert await button.get_attribute("aria-pressed") == "true"
    assert await page.locator("#taskbar [data-window-button='summary']").get_attribute("aria-pressed") == "false"

    # Enter на значке тоже открывает
    await desk.locator("[data-launch='sla']").focus()
    await page.keyboard.press("Enter")
    await page.locator("[data-window='sla']").wait_for()
    assert await button.get_attribute("aria-pressed") == "false"

    # свернуть в панель и вернуть кнопкой панели
    await button.click()
    assert await button.get_attribute("aria-pressed") == "true"
    await window.get_by_role("button", name="Свернуть").click()
    await window.wait_for(state="hidden")
    assert await button.get_attribute("aria-pressed") == "false"
    await button.click()
    await window.wait_for()
    assert await button.get_attribute("aria-pressed") == "true"

    # развернуть кнопкой и двойным щелчком по заголовку
    await window.get_by_role("button", name="Развернуть").click()
    assert (await window.bounding_box())["width"] >= 1270
    await window.get_by_role("button", name="Восстановить").click()
    assert (await window.bounding_box())["width"] < 1000
    await window.locator(".titlebar h2").dblclick()
    assert (await window.bounding_box())["width"] >= 1270
    await window.locator(".titlebar h2").dblclick()
    assert (await window.bounding_box())["width"] < 1000

    # перетащить за заголовок
    before = await window.bounding_box()
    bar = await window.locator(".titlebar h2").bounding_box()
    await page.mouse.move(bar["x"] + 20, bar["y"] + 5)
    await page.mouse.down()
    await page.mouse.move(bar["x"] - 80, bar["y"] + 45)
    await page.mouse.up()
    moved = await window.bounding_box()
    assert moved["x"] < before["x"]

    # после перезагрузки: те же окна на тех же местах, свёрнутое осталось свёрнутым,
    # закрытая сводка сама не открывается
    # первое нажатие поднимает окно, второе сворачивает
    sla = page.locator("#taskbar [data-window-button='sla']")
    await sla.click()
    assert await sla.get_attribute("aria-pressed") == "true"
    await sla.click()
    await page.locator("[data-window='sla']").wait_for(state="hidden")
    await summary.get_by_role("button", name="Закрыть", exact=True).click()
    await page.reload()
    await window.wait_for()
    assert abs((await window.bounding_box())["x"] - moved["x"]) < 1
    assert await page.locator("[data-window='sla']").is_hidden()
    await page.locator("#taskbar [data-window-button='sla']").wait_for()
    assert await summary.count() == 0
    await shot(page, "1280-desktop")

    await page.locator("#taskbar").get_by_role("button", name="Пуск").click()
    await page.get_by_role("menuitem", name="Выйти").click()
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_hash_opens_the_matching_window_or_app(served, chromium):
    page, problems = await open_console(chromium, served, 1280, "#task:main:T-held")
    card = page.locator("[data-window='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    assert await card.evaluate("node => node.classList.contains('window')")
    # ссылка ведёт прямо в окно: сводка по умолчанию поверх неё не открывается
    assert await page.locator("[data-window='summary']").count() == 0

    phone, phone_problems = await open_console(chromium, served, 375, "#settings")
    await phone.locator("[data-window='settings'] [data-hit='money_and_secrets']").wait_for()
    assert await phone.locator("[data-screen='home']").is_hidden()
    await phone.evaluate("location.hash = 'tasks'")
    await phone.locator("[data-window='tasks']").wait_for()
    assert problems == phone_problems == []


async def test_phone_home_screen_opens_full_screen_apps_and_switches(served, chromium):
    page, problems = await open_console(chromium, served, 375)
    summary = page.locator("[data-window='summary']")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    taskbar = page.locator("#taskbar")
    await taskbar.get_by_role("button", name="Домой").click()
    home = page.locator("[data-screen='home']")
    await home.wait_for()
    assert await summary.is_hidden()
    for app in ["summary", "tasks", "executors", "sla", "sites", "settings"]:
        assert await home.locator(f"[data-launch='{app}']").count() == 1
    await shot(page, "375-home-screen")

    await home.locator("[data-launch='executors']").click()
    executors = page.locator("[data-window='executors']")
    await executors.locator("[data-agent='claude']").wait_for()
    assert (await executors.bounding_box())["width"] == 375
    assert await home.is_hidden()

    await taskbar.get_by_role("button", name="Открытые").click()
    switcher = page.locator("#switcher")
    await switcher.get_by_role("button", name="Сводка", exact=True).click()
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    assert await executors.is_hidden()
    await summary.get_by_role("button", name="Закрыть", exact=True).click()
    await executors.wait_for()
    assert await summary.count() == 0

    await taskbar.get_by_role("button", name="Домой").click()
    await home.get_by_role("button", name="Выйти").click()
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_sign_out_closes_the_stream_here_and_in_other_tabs(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    other = await page.context.new_page()
    await other.goto(f"{served}/console/")
    for tab in (page, other):
        await tab.wait_for_function("document.documentElement.dataset.live === 'online'")
    await page.locator("#taskbar").get_by_role("button", name="Пуск").click()
    await page.get_by_role("menuitem", name="Выйти").click()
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
    home = page.locator("[data-window='summary']")
    await home.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await page.locator("[data-live-status][data-state='online']").wait_for()
    assert await page.locator("[data-live-status]").get_attribute("title") == "на связи"
    await page.evaluate("window.__marker = 1")
    await home.get_by_label("Ответ").fill("my.zap")
    await open_app(page, 1280, "tasks")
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
