"""Пульт Vera OS в настоящем Chromium на 375/768/1280: док, одно окно с разделами, Офис и окна Studio.

Без Chromium тест пропускается; `CONSOLE_E2E=1` (отдельный job CI) делает пропуск ошибкой.
Снимки экрана пишутся в `CONSOLE_SHOTS`, если переменная задана. Ответы `api/studio/*`
(Брокер, Вера, Агенты) подменяются в браузере: здесь проверяется только интерфейс.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn
from console_kit import console_app, console_token, seed_guard_hit, seed_tasks
from dashboard.console import session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

playwright = pytest.importorskip("playwright.async_api")
pytestmark = pytest.mark.asyncio
WIDTHS = {375: 740, 768: 1000, 1280: 800}
ATLAS = {
    "agent_def_id": "atlas", "name": "Атлас", "model": "codex-sub/test", "active": True, "version": 1,
    "persona": "Зона ответственности: Координация\nРазбери входящие задачи.", "created_at": "2026-12-01T00:00:00",
    "used": 2, "policy": {"role": "Руководитель", "department": "Офис", "lead": None, "sources": ["queue"],
                          "peers": [], "limit": None, "rules": "", "rev": 1},
}
STUDIO = {
    "team": {"agents": [ATLAS], "runs": [], "attempts": [], "now": "2026-12-13T00:00:00",
             "plans": [{"id": "morning", "title": "Утренняя планёрка", "rev": 1, "trigger": "manual",
                        "time": "09:00", "weekday": 0, "enabled": False, "priority": "batch", "next": None,
                        "steps": [{"agent": "atlas", "prompt": "Сводка", "review": False, "version": 1,
                                   "policy": 1}]}]},
    "models": [{"id": "codex-sub/test", "name": "test", "owned_by": "codex-sub", "billing_type": "subscription",
                "capabilities": ["chat:fast"], "eligible": True}],
    "usage": {"total": {"calls": 120, "tokens_in": 10, "tokens_out": 5}, "by_day": [], "by_capability": [],
              "limits": {"today_usd": 1, "month_usd": 5, "monthly_cap_usd": 20, "daily_cap_usd": None},
              "from": "2026-12-01", "to": "2026-12-04"},
    "jobs": {"jobs": [], "more": False},
    "pool": {"total": 24, "alive": 23, "cooldown": 1, "dead": 0},
    "runtime": {"paused": False, "hourly": 10, "sources": [
        {"key": "gmail", "title": "Почта", "how": "Пример", "state": "connected", "connected": True, "broken": False},
        {"key": "zalo", "title": "Zalo", "how": "", "state": "expired", "connected": False, "broken": True}]},
    "hub": {"endpoints": [], "members": [], "events": []},
    "settings": [{"key": "backfill_max_per_hour", "label": "Лимит", "value": "10", "unit": "в час",
                  "kind": "int", "default": "10"}],
}
STUDIO_SECTIONS = {
    "broker": ["usage", "models", "assignment", "jobs", "pool"],
    "vera": ["sources", "processing", "hub", "hublog", "connected"],
    "team": ["department", "disconnected", "people", "org", "duties", "schedule", "approvals", "access", "policy", "log"],
}
OFFICE_SECTIONS = ["inbox", "tasks", "connectors", "sla", "settings", "events", "sites"]


@pytest_asyncio.fixture
async def served(sqlite_db, monkeypatch, request) -> AsyncIterator[str]:
    await seed_tasks()
    await seed_guard_hit()
    application = console_app()
    if getattr(request, "param", None) == "retired":
        from dashboard.console.legacy_pages import RetiredPages

        application.add_middleware(RetiredPages)
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1",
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


async def studio_api(route) -> None:
    path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
    if route.request.method == "POST" and path == "tasks":
        body = {"room": "main", "task_id": "T-free", "created": True}
    else:
        body = STUDIO.get(path, {})
    await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))


async def open_console(browser, base: str, width: int, fragment: str = "#summary"):
    context = await browser.new_context(viewport={"width": width, "height": WIDTHS[width]},
                                        reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(),
                                "url": base}])
    await context.route(re.compile(r"/console/api/studio/"), studio_api)
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.set_default_timeout(11000)
    await page.goto(f"{base}/console/{fragment}")
    return page, problems


async def shot(page, name: str) -> None:
    if folder := os.environ.get("CONSOLE_SHOTS"):
        await page.screenshot(path=str(Path(folder) / f"{name}.png"))


async def no_sideways_scroll(page) -> bool:
    return await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def window(page, app: str):
    return page.locator(f".win[data-win='{app}']")


def view(page, section: str):
    if section == "summary":
        return page.locator("#launcher [data-view=summary]")
    return page.locator(f".win[data-win='office'] [data-view='{section}']")


async def go(page, app: str, section: str) -> None:
    """Кнопка приложения в доке, затем раздел в боковой панели окна."""
    if section == "summary":
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await page.locator("#launcher").wait_for()
        return
    await page.locator(f"#dock [data-id='{app}']").click()
    pane = window(page, app)
    parent = await page.evaluate("async key => (await import('./static/js/apps.js')).parentOf(key)", section)
    mobile = await page.evaluate("innerWidth < 851")
    await pane.locator(f"aside [data-section='{section if mobile else parent}']").click()
    if not mobile and parent != section:
        await pane.locator(f"[data-tab='{section}']").click()
    assert await page.locator(".win:visible").count() == 1


@pytest.mark.parametrize("width", [375, 1280])
async def test_listener_before_pairing(served, chromium, sqlite_db, width):
    from dashboard.console.studio_team import state

    await state.put("connector", "listener", {"seen": state.clock()})
    page, errors = await open_console(chromium, served, width, "#inbox")
    page.set_default_timeout(7000)
    writes = []
    page.on("request", lambda r: writes.append(r.method) if r.method != "GET" else None)
    inbox = view(page, "inbox")
    tile = inbox.locator(".inbox-source").filter(has_text="Listener")
    await tile.get_by_text("На связи").click()
    await inbox.get_by_text("Управлять подключением").click()
    section = view(page, "connectors")
    card = section.locator('[data-connector="listener"]')
    await section.locator('[data-connector="listener"].chosen').wait_for()
    assert await section.locator("article").first.get_attribute("data-connector") == "listener"
    await section.get_by_role("button", name=re.compile("^Подключены")).click()
    await card.get_by_text("На связи", exact=True).wait_for()
    await card.locator("summary").click()
    await card.get_by_text("Устройство не подтверждено", exact=True).wait_for()
    assert not await card.get_by_text("Подтверждено владельцем").count()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-listener-online")
    await card.get_by_role("button", name="Подтвердить устройство").click()
    await section.locator("form code").filter(has_text="--device-code").wait_for()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await section.get_by_role("button", name="Отмена").click()
    await card.wait_for()
    assert not writes and not errors
    assert not await state.rows("listener_device")
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_listener_devices(served, chromium, sqlite_db, width):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from test_console_devices import approval, proof

    page, errors = await open_console(chromium, served, width, "#connectors")
    page.set_default_timeout(7000)
    section = view(page, "connectors")
    await section.get_by_text("Облако · Google API").wait_for()
    await section.get_by_text("Сервер · Telegram MTProto").wait_for()
    await section.get_by_text("Нет привязки к пульту", exact=True).wait_for()
    first, second = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()

    async def submit(key):
        form = section.locator(".connector-form")
        await form.get_by_label("Код установки").fill(approval(key)["code"])
        await form.get_by_label("Имя устройства").fill("Demo")
        await form.get_by_label("Модель").fill("Notebook")
        await form.get_by_text("Подтвердить устройство").click()
        await form.wait_for(state="detached")
        await section.get_by_text("Ждём сигнал", exact=True).first.wait_for()
        reply = await page.request.post(served + "/console/listener/signal", data=proof(key))
        assert reply.status == 204
        await section.get_by_text("Обновить статус").click()
        await section.get_by_text("Ждём сигнал", exact=True).first.wait_for(state="detached")

    for key in (first, second):
        await section.get_by_text("Добавить Listener").click()
        await submit(key)
    cards = section.locator('article[data-connector^="listener-"]')
    assert await cards.count() == 2
    assert len(set(await cards.locator("h2").all_text_contents())) == 2
    selected = await cards.first.get_attribute("data-connector")
    await section.get_by_role("combobox").select_option(selected)
    card = section.locator('[data-connector="' + selected + '"].chosen')
    await card.locator("summary").click()
    await card.get_by_text("Подтверждено владельцем").wait_for()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await card.evaluate("el => el.scrollIntoView({block:'start'})")
    await shot(page, f"{width}-listener-devices")
    await card.get_by_text("Переименовать").click()
    await section.get_by_label("Имя устройства").fill("Office")
    await section.get_by_text("Сохранить название").click()
    await card.get_by_role("heading", name="Listener · Office").wait_for()
    await card.get_by_role("button", name="Отключить от пульта").click()
    await section.locator("form").get_by_role("button", name="Отключить от пульта").click()
    await card.get_by_text("Отключён", exact=True).wait_for()
    assert await cards.get_by_text("Подключён", exact=True).count() == 1
    await card.get_by_text("Переподключить").click()
    from dashboard.console.listener_devices import device_id

    target = first if selected.endswith(device_id(approval(first)["code"])) else second
    await submit(target)
    assert await cards.get_by_text("Подключён", exact=True).count() == 2
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_server_whatsapp_explicit_pairing(served, chromium, monkeypatch, width):
    import base64

    from dashboard.console import whatsapp

    calls = []

    async def receiver(action, **body):
        calls.append(action)
        if action in ("start", "poll"):
            assert body["session"]
            # A checkerboard, never a working QR.
            pixels = base64.b64encode(bytes(i % 2 for i in range(21**2))).decode()
            return {"state": "pairing", "remaining": 119, "image": {"size": 21, "pixels": pixels}}
        return {"state": "new"}

    monkeypatch.setenv("WA_SOCKET", "/fixture")
    monkeypatch.setattr(whatsapp, "call", receiver)
    page, errors = await open_console(chromium, served, width, "#connectors")
    section = view(page, "connectors")
    begin = section.get_by_role("button", name="Подключить WhatsApp", exact=True)
    await begin.click()
    await section.get_by_text("WhatsApp на сервере", exact=True).wait_for()
    assert set(calls) == {"status"}
    await section.get_by_role("button", name="Показать QR-код").click()
    await section.locator("canvas").wait_for()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert calls.count("start") == 1
    assert await section.locator("canvas").evaluate("""el => {
        const rect = el.getBoundingClientRect();
        return [rect.top+1, rect.bottom-1].every(y => document.elementFromPoint(rect.x+10, y) === el);
    }""")
    await shot(page, f"{width}-wa-fixture")
    async with page.expect_response(re.compile("whatsapp/cancel")):
        await section.get_by_role("button", name="Отменить", exact=True).click()
    await begin.wait_for()
    assert not await section.locator("canvas").count()
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("served", ["retired"], indirect=True)
@pytest.mark.parametrize("width", [375, 1280])
async def test_old_source_bookmarks(served, chromium, monkeypatch, width):
    page, errors = await open_console(chromium, served, width)
    monkeypatch.setenv("CONSOLE_BASE_URL", served + "/console")
    writes = []
    page.on("request", lambda req: writes.append(req.method) if req.method != "GET" else None)
    try:
        for path in ("/sources", "/sources/gmail", "/sources#open=instagram"):
            await page.goto(served + path)
            await page.get_by_role("heading", name="Коннекторы", exact=True).wait_for()
            assert page.url == served + "/console/#connectors"
            assert not await page.evaluate("document.referrer")
        assert not writes and not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_connectors_from_inbox_and_queue(served, chromium, sqlite_db, monkeypatch, width):
    """Форма вне пульта всегда подменена. API списка и отключения работает с SQLite."""
    from dashboard.console import connectors
    from sqlalchemy import update
    from vera_shared.db.models_sources import GmailAccountRow

    monkeypatch.setattr(connectors, "gmail_oauth_configured", lambda: True)
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.invalid")
    page, errors = await open_console(chromium, served, width, "#inbox")
    page.set_default_timeout(7000)
    forms, writes = [], []

    async def fake_form(route):
        forms.append(route.request.url)
        await route.fulfill(content_type="text/html", body="Access denied")

    await page.context.route("https://dashboard.invalid/**", fake_form)
    page.on("request", lambda r: writes.append(r.url) if r.method == "POST" else None)
    await view(page, "inbox").get_by_role("button", name="Коннекторы").click()
    section = view(page, "connectors")
    gmail = section.locator('[data-connector="gmail"]')
    await gmail.get_by_text("Не подключён", exact=True).wait_for()
    assert not forms and not writes
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not await section.locator('[data-connector="zalo"] a, [data-connector="whatsapp"] a').count()
    await shot(page, f"{width}-connectors")
    jump = section.get_by_role("combobox", name="Перейти к коннектору")
    for key in ("whatsapp", "zalo", "gmail"):
        await jump.select_option(key)
        await section.locator(f'[data-connector="{key}"].chosen').wait_for()
        if key == "whatsapp":
            await shot(page, f"{width}-device")
    async with page.expect_popup() as popup:
        await gmail.get_by_role("link", name="Подключить", exact=True).click()
    await (await popup.value).close()
    assert forms == ["https://dashboard.invalid/sources/gmail/connect"]
    await gmail.get_by_text("Продолжить проверку").click()
    await section.get_by_role("status").wait_for()
    await gmail.get_by_text("Не подключён", exact=True).wait_for()
    async with sqlite_db() as db:
        db.add(GmailAccountRow(email="fixture", refresh_token_enc="fixture", needs_reauth=True))
    await go(page, "office", "tasks")
    alerts = view(page, "tasks").locator(".connector-alerts button")
    await alerts.filter(has_text="Gmail").click()
    assert await alerts.count() == 1
    await section.locator('[data-connector="gmail"].chosen').wait_for()
    await gmail.get_by_text("Нужен повторный вход").wait_for()
    await shot(page, f"{width}-reauth")
    async with page.expect_popup() as popup:
        await gmail.get_by_role("link", name="Переподключить").click()
    await (await popup.value).close()
    async with sqlite_db() as db:
        await db.execute(update(GmailAccountRow).values(needs_reauth=False))
    await gmail.get_by_text("Продолжить проверку").click()
    await gmail.get_by_text("Подключён", exact=True).wait_for()
    await gmail.get_by_text("Отключить", exact=True).click()
    await gmail.get_by_text("Отмена").click()
    assert not writes
    await gmail.get_by_text("Отключить", exact=True).click()
    await shot(page, f"{width}-disconnect")
    await gmail.get_by_text("Подтвердить отключение").click()
    await gmail.get_by_text("Отключён", exact=True).wait_for()
    assert len(writes) == 1 and writes[0].endswith("/connectors/gmail/disconnect")
    assert len(forms) == 2 and not errors
    await page.context.close()


@pytest.mark.parametrize("width", list(WIDTHS))
async def test_every_office_section_and_owner_actions(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    summary = view(page, "summary")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await summary.get_by_text("Какой домен?").wait_for()
    assert await page.locator("#dock button").count() == 5
    assert await page.locator(".win:visible").count() == 0
    assert await page.locator("#dock [data-id='office'] .counter").inner_text() == "1"
    assert await page.locator("#bar [data-live-status]").count() == 1
    assert await page.locator("b:text('задача')").count() == 0
    await page.locator("#launcher .desk-metrics").get_by_text("Онлайн", exact=True).wait_for()
    await page.locator("#launcher .desk-metrics").get_by_text("1,00 $", exact=True).wait_for()
    assert await page.locator("#launcher .desk-metric").count() == 5
    # на карточке вопрос open и вопрос answered: ответить можно только на первый
    assert await summary.get_by_role("button", name="Ответить").count() == 1
    assert await summary.get_by_text("Какой порт?").count() == 0
    await shot(page, f"{width}-home")

    await go(page, "office", "tasks")
    board = view(page, "tasks").locator(".board")
    await board.wait_for()
    assert await board.locator("[data-column]").evaluate_all(
        "cols => cols.map(c => c.dataset.column)") == ["me", "new", "work", "stuck", "done"]
    assert await board.locator("[data-column='me'] [data-task='T-held']").count() == 1
    assert await board.locator("[data-column='new'] [data-task='T-free']").count() == 1
    assert await board.locator("[data-column='me'] .count").inner_text() == "1"
    assert await board.locator("[data-column='done'] .kempty").count() == 1
    assert await summary.is_hidden()
    await shot(page, f"{width}-tasks")

    await board.locator("[data-task='T-held']").click()
    card = page.locator("[data-card='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    assert await board.is_hidden()
    assert page.url.endswith("#task:main:T-held")
    assert await card.get_by_role("button", name="Ответить").count() == 1
    await card.locator("[data-action='pause']").click()
    await card.get_by_label("Причина").fill("проверка пульта")
    await card.get_by_label("Причина").press("Enter")
    await card.locator("[data-action='resume']").wait_for()
    await card.get_by_label("Ответ").fill("my.zapleo.com")
    await card.get_by_role("button", name="Ответить").click()
    await card.get_by_text("my.zapleo.com").first.wait_for()
    await shot(page, f"{width}-task")
    await page.locator(".win[data-win='office'] .inspector").get_by_role("button", name="Назад").click()
    await board.locator("[data-task='T-free']").wait_for()
    assert await card.count() == 0
    assert page.url.endswith("#tasks")

    await go(page, "team", "people")
    await window(page, "team").locator('[data-studio-section="people"]').locator("[data-agent='claude'][data-session='s-1']").wait_for()
    await shot(page, f"{width}-executors")

    await go(page, "office", "sla")
    await view(page, "sla").get_by_role("heading", name="Цель выполнена", exact=False).or_(
        view(page, "sla").get_by_role("heading", name="Пока нечего считать")).first.wait_for()

    await go(page, "office", "sites")
    sites = view(page, "sites")
    await sites.get_by_text("Cloudflare не подключён").wait_for()
    connect = sites.locator("form[data-cloudflare='connect']")
    field = connect.get_by_label("Токен Cloudflare")
    assert await field.get_attribute("type") == "password"
    await field.fill("not a token!")
    await connect.get_by_role("button", name="Подключить").click()
    await connect.get_by_text("не похоже на токен").wait_for()
    assert await field.input_value() == ""
    # отказ 422 здесь ожидаемый: браузер сам пишет его в консоль
    problems[:] = [p for p in problems if "status of 422" not in p]
    await shot(page, f"{width}-sites")

    await page.evaluate("location.hash = 'cloudflare'")
    await page.wait_for_url("**/#sites")
    await view(page, "sites").locator("form[data-cloudflare='connect']").wait_for()

    await go(page, "office", "settings")
    rules = view(page, "settings")
    guard = rules.locator("[data-guard='protected_branch']")
    choice = guard.get_by_label("Режим protected_branch")
    assert await choice.locator("option[value='enforce']").is_disabled()
    await choice.select_option("off")
    await guard.get_by_label("Почему меняем").fill("пора")
    await guard.get_by_role("button", name="Применить").click()
    await guard.locator("p.faint", has_text="пора").wait_for()
    assert await choice.input_value() == "off"
    await rules.locator("[data-rollback='protected_branch:1']").click()
    await rules.get_by_label("Почему откатываем").fill("рано")
    await rules.get_by_role("button", name="Откатить").click()
    await guard.locator("p.faint", has_text="рано").wait_for()
    assert await choice.input_value() == "observe"
    await shot(page, f"{width}-settings")

    await go(page, "office", "events")
    await view(page, "events").locator("[data-hit='money_and_secrets']").wait_for()

    for section in OFFICE_SECTIONS:
        assert await window(page, "office").locator(f".sections-menu option[value='{section}']").count() == 1
    assert await no_sideways_scroll(page)
    assert problems == []


@pytest.mark.parametrize("width", list(WIDTHS))
async def test_studio_apps_render_their_sections(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    for app, sections in STUDIO_SECTIONS.items():
        for section in sections:
            await go(page, app, section)
            content = window(page, app).locator(".content")
            await content.locator("h1").first.wait_for()
            assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), section
        await shot(page, f"{width}-{app}")
    await go(page, "broker", "pool")
    await page.get_by_text("Пул ключей · 24").wait_for()
    await go(page, "team", "people")
    await window(page, "team").locator("[data-profile=atlas]").click()
    await window(page, "team").locator(".inspector").get_by_text("Права и связи", exact=True).wait_for()
    await page.keyboard.press("Escape")

    # «Новая задача» у доски (на телефоне «Создать» в верхней панели скрыт) — форма Studio,
    # задача уходит в очередь и открывается наша карточка
    await go(page, "office", "tasks")
    await view(page, "tasks").locator("[data-new-task]").click()
    form = page.locator(".win[data-win='office'] .inspector")
    await form.get_by_placeholder("Что нужно сделать?").fill("Офис")
    await form.locator("textarea").fill("Тестовый результат")
    await form.locator("button[type='submit']").click()
    await page.locator("[data-card='task:main:T-free']").get_by_text("Свободная <b>задача</b>").first.wait_for()

    await page.get_by_title("Сменить тему").click()
    assert await page.locator("body.dark").count() == 1
    assert await no_sideways_scroll(page)
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_kanban_area_switch_filters_and_remembers(served, chromium, width):
    await tasks.claim(room="main", task_id="T-work", agent="codex", lease_seconds=60,
                      title="Рабочая задача", paths=["D:/Projects/SintOS/api"])
    await tasks.release(room="main", task_id="T-work", agent="codex", fencing_token=1,
                        status="open")
    page, problems = await open_console(chromium, served, width)
    await go(page, "office", "tasks")
    board = view(page, "tasks").locator(".board")
    await board.locator("[data-task='T-work']").wait_for()
    switch = view(page, "tasks").get_by_role("group", name="Область")
    await switch.get_by_role("button", name="Работа").click()
    await board.locator("[data-task='T-held']").wait_for(state="detached")
    assert await board.locator("[data-task]").evaluate_all(
        "cards => cards.map(c => c.dataset.task)") == ["T-work"]
    assert await board.locator("[data-column='me'] .kempty").count() == 1
    # адрес помнит раздел: после перезагрузки снова доска
    await page.reload()
    await board.locator("[data-task='T-work']").wait_for()
    assert await switch.get_by_role("button", name="Работа").get_attribute("aria-pressed") == "true"
    await switch.get_by_role("button", name="Личное").click()
    await board.locator("[data-task='T-held']").wait_for()
    assert await board.locator("[data-task='T-work']").count() == 0
    await switch.get_by_role("button", name="Все").click()
    await board.locator("[data-task='T-work']").click()
    await page.locator("[data-card='task:main:T-work']").get_by_text("Рабочая задача").first.wait_for()
    assert await no_sideways_scroll(page)
    assert problems == []


async def test_board_live_titles_age_and_reorder_keep_the_right_action(served, chromium):
    page, problems = await open_console(chromium, served, 375)
    result = await page.evaluate("""async () => {
      const {kanbanBoard} = await import("./static/js/views/kanban.js");
      const {draw} = kanbanBoard();
      const root = document.createElement("div");
      const selected = [];
      const open = (_, p) => selected.push(p.taskId);
      const items = Array.from({length:200}, (_, i) => ({
        task_id:String(i), room:"main", title:"Задача " + i, area:"personal",
        state:"in_progress", age_s:30, responsible:"Acer"
      }));
      root.append(...draw({items}, open, () => {}));
      const first = root.querySelector(".kcard");
      const refresh = () => draw({items}, open, () => {}, 0, {}, root);
      items.forEach(item => { item.title += " готова"; item.age_s = 120; });
      refresh();
      first.click();
      const count = [...root.querySelectorAll(".kcard")].filter(el =>
        el.querySelector(".title").textContent.endsWith(" готова") &&
        el.querySelector(".age").textContent === "2\\u00a0мин").length;
      items.reverse();
      items[0].responsible = "Cloud";
      refresh();
      const top = root.querySelector(".kcard");
      top.click();
      return [count, root.querySelectorAll(".kcard")[199] === first,
        top.textContent.includes("Cloud"), selected];
    }""")
    assert result == [200, True, True, ["0", "199"]]
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_summary_area_switch_is_shared_with_the_board(served, chromium, width):
    await tasks.claim(room="main", task_id="T-work", agent="codex", lease_seconds=60,
                      title="Рабочая задача", paths=["D:/Projects/SintOS/api"])
    await tasks.release(room="main", task_id="T-work", agent="codex", fencing_token=1,
                        status="open")
    page, problems = await open_console(chromium, served, width)
    summary = view(page, "summary")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    switch = summary.get_by_role("group", name="Область")
    # вопрос T-held — личная задача: в «Работе» его нет, цифры — только рабочих задач
    await switch.get_by_role("button", name="Работа").click()
    await summary.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    await summary.locator("details[data-key=history]").evaluate("el => el.open=true")
    await summary.locator("[data-area-note]").wait_for()
    assert await switch.get_by_role("button", name="Работа").get_attribute("aria-pressed") == "true"
    await go(page, "office", "tasks")
    board = view(page, "tasks").locator(".board")
    await board.locator("[data-task='T-work']").wait_for()
    assert await board.locator("[data-task]").evaluate_all(
        "cards => cards.map(c => c.dataset.task)") == ["T-work"]
    await page.reload()
    await go(page, "office", "summary")
    await summary.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    await switch.get_by_role("button", name="Все").click()
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    assert await summary.locator("[data-area-note]").count() == 0
    assert problems == []


async def closed_counts_match(page, expected: dict[str, int]) -> None:
    """Область выбирается на сводке; затем доска и сводка показывают одно число закрытых за 24 ч."""
    summary = view(page, "summary")
    done = view(page, "tasks").locator("[data-column='done']")
    for area, closed in expected.items():
        await go(page, "office", "summary")
        await summary.locator(f"[role='group'] [data-area='{area}']").click()
        await summary.locator("[data-figure='закрыто за 24 ч'] b").filter(
            has_text=re.compile(f"^{closed}$")).wait_for()
        await go(page, "office", "tasks")
        await done.locator(".count").filter(has_text=re.compile(f"^{closed}$")).wait_for()
        listed = await done.locator("[data-task]").count()
        note = done.locator("[data-shown]")
        if listed < closed:
            assert await note.inner_text() == f"показано {listed} из {closed}"
        else:
            assert await note.count() == 0


async def test_closed_today_matches_between_summary_and_board(served, chromium):
    for task_id, paths in (("C-1", None), ("C-2", None), ("C-W", ["D:/Projects/SintOS/api"])):
        await tasks.claim(room="main", task_id=task_id, agent="codex", lease_seconds=60,
                          title=task_id, paths=paths)
        await tasks.release(room="main", task_id=task_id, agent="codex", fencing_token=1,
                            status="done")
    page, problems = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await closed_counts_match(page, {"all": 3, "work": 1, "personal": 2})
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
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await closed_counts_match(page, {"all": 5, "work": 2, "personal": 3})
    assert "Готово за 24 ч" in await view(page, "tasks").locator("[data-column='done'] h2").inner_text()
    assert await view(page, "tasks").locator("[data-shown]").inner_text() == "показано 2 из 3"
    assert problems == []


async def test_answer_in_the_summary_clears_the_question(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    summary = view(page, "summary")
    await summary.get_by_label("Ответ").fill("my.zapleo.com")
    await summary.get_by_role("button", name="Ответить").click()
    await summary.get_by_role("heading", name="Ничего не ждёт тебя").wait_for()
    assert problems == []


async def test_desktop_window_minimizes_maximizes_moves_and_remembers(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await go(page, "office", "tasks")
    office = window(page, "office")
    dock = page.locator("#dock [data-id='office']")
    assert await dock.get_attribute("aria-pressed") == "true"

    # другое приложение заменяет окно: видно одно
    await page.locator("#dock [data-id='vera']").click()
    await window(page, "vera").locator(".content h1").first.wait_for()
    assert await office.is_hidden()
    assert await dock.get_attribute("aria-pressed") == "false"
    await dock.click()
    await office.wait_for()

    # свернуть — стол с заставкой, док возвращает окно
    await office.get_by_role("button", name="Свернуть").click()
    await office.wait_for(state="hidden")
    await page.locator("#launcher").wait_for()
    await dock.click()
    await office.wait_for()

    restored = (await office.bounding_box())["width"]
    assert restored < 1250
    await office.get_by_role("button", name="Развернуть").click()
    assert (await office.bounding_box())["width"] >= 1270
    await office.locator(".titlebar strong").dblclick()
    assert (await office.bounding_box())["width"] == pytest.approx(restored, abs=1)

    before = await office.bounding_box()
    bar = await office.locator(".titlebar strong").bounding_box()
    await page.mouse.move(bar["x"] + 20, bar["y"] + 5)
    await page.mouse.down()
    await page.mouse.move(bar["x"] - 30, bar["y"] + 25)
    await page.mouse.up()
    moved = await office.bounding_box()
    assert moved["x"] < before["x"]
    await page.reload()
    await view(page, "tasks").wait_for()
    assert abs((await office.bounding_box())["x"] - moved["x"]) < 2

    await page.keyboard.press("Control+k")
    search = office.locator(".inspector")
    await search.get_by_role("searchbox").fill("Сайты")
    await search.get_by_role("button", name="Офис · Сайты").click()
    await view(page, "sites").wait_for()
    assert page.url.endswith("#sites")
    await shot(page, "1280-desktop")

    await page.locator("#bar .brand").click()
    await page.locator("#popover").get_by_role("button", name="Выйти").click()
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_hash_opens_the_matching_app_section_or_task(served, chromium):
    page, problems = await open_console(chromium, served, 1280, "#task:main:T-held")
    card = page.locator("[data-card='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    assert await window(page, "office").is_visible()
    await page.evaluate("location.hash = 'hub'")
    await window(page, "vera").get_by_role("heading", name="Хаб MCP").wait_for()
    assert await window(page, "office").is_hidden()

    phone, phone_problems = await open_console(chromium, served, 375, "#settings")
    await view(phone, "settings").locator("[data-guard='protected_branch']").wait_for()
    await phone.evaluate("location.hash = 'tasks'")
    await view(phone, "tasks").locator(".board").wait_for()
    await phone.evaluate("location.hash = 'home'")
    await view(phone, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    assert problems == phone_problems == []


async def test_phone_layout_full_screen_window_and_scrolling_sections(served, chromium):
    page, problems = await open_console(chromium, served, 375)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await go(page, "office", "tasks")
    office = window(page, "office")
    assert (await office.bounding_box())["width"] >= 360
    side = office.locator("aside")
    # разделы — строкой над экраном, прокручиваются вбок; сама страница вбок не едет
    assert (await side.bounding_box())["height"] < 70
    assert await side.evaluate("e => e.scrollWidth > e.clientWidth")
    for app in ["office", "team", "broker", "finance", "vera"]:
        assert await page.locator(f"#dock [data-id='{app}']").is_visible()
    await side.locator("[data-section='sites']").click()
    await view(page, "sites").locator("form[data-cloudflare='connect']").wait_for()
    assert await no_sideways_scroll(page)
    await shot(page, "375-phone")
    assert problems == []


async def test_sign_out_closes_the_stream_here_and_in_other_tabs(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    other = await page.context.new_page()
    await other.goto(f"{served}/console/")
    for tab in (page, other):
        await tab.locator('html[data-live="online"]').wait_for(state="attached")
    await page.locator("#bar .brand").click()
    await page.locator("#popover").get_by_role("button", name="Выйти").click()
    # другая вкладка узнаёт о выходе сама, без действий пользователя
    for tab in (page, other):
        await tab.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_sign_in_pages_load_their_styles(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 740})
    page = await context.new_page()
    failed: list[str] = []
    page.on("response", lambda r: failed.append(r.url) if r.status >= 400 else None)
    page.on("console", lambda m: failed.append(m.text) if m.type == "error" else None)
    for path, text in (("/console/", "Войти через Telegram"), ("/console/auth/callback", "Вход не подтверждён")):
        await page.goto(f"{served}{path}", wait_until="networkidle")
        await page.get_by_text(text).first.wait_for()
        assert "dusk.webp" in await page.evaluate("getComputedStyle(document.body).backgroundImage")
    assert failed == []


async def test_sign_in_code_from_the_fragment_opens_the_console_once(served, chromium):
    code = session.issue_code(session.state_of("nonce-1"))
    requested: list[str] = []
    context = await chromium.new_context(viewport={"width": 375, "height": 740},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "nonce-1", "url": served}])
    page = await context.new_page()
    page.on("request", lambda r: requested.append(r.url))
    await page.goto(f"{served}/console/auth/callback#code={code}")
    await page.locator("#launcher").wait_for()
    assert "#" not in page.url
    assert page.url.split("#")[0] == f"{served}/console/"
    assert "code=" not in page.url
    assert not any("code=" in url.split("#")[0] for url in requested)

    await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "nonce-1", "url": served}])
    await page.goto(f"{served}/console/auth/callback#code={code}")
    await page.get_by_text("Вход не подтверждён или устарел.").wait_for()
    assert code.split(".")[0] not in page.url


async def test_screens_update_live_without_reload_and_keep_typed_answer(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    summary = view(page, "summary")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    status = page.locator("#bar [data-live-status]")
    await page.locator("#bar [data-live-status][data-state='online']").wait_for()
    assert await status.get_attribute("title") == "на связи"
    await page.evaluate("window.__marker = 1")
    await summary.get_by_label("Ответ").fill("my.zap")

    async def renamed_task(route):
        card = await (await route.fetch()).json()
        card["item"]["title"] = "Новое название"
        await route.fulfill(json=card)

    await page.route("**/api/tasks/main/T-held", renamed_task)
    await go(page, "office", "tasks")
    board = view(page, "tasks")
    await board.locator("[data-task='T-free']").wait_for()

    await tasks.claim(room="main", task_id="T-live", agent="codex", lease_seconds=900,
                      title="Живая задача")
    await board.locator("[data-task='T-live']").wait_for(timeout=15000)
    # сводка не пересоздавалась при переключении разделов: набранный ответ на месте
    await go(page, "office", "summary")
    await summary.locator(".ask label").get_by_text("Новое название", exact=False).wait_for()
    assert await summary.get_by_label("Ответ").input_value() == "my.zap"

    await summary.get_by_label("Ответ").fill("")
    await summary.get_by_label("Ответ").blur()
    asked = [q for q in await questions.questions_of("main", "T-held") if q["status"] == "open"]
    await questions.answer(room="main", task_id="T-held", qid=asked[0]["qid"], text="с сервера")
    await summary.get_by_role("heading", name="Ничего не ждёт тебя").wait_for(timeout=15000)
    assert await page.evaluate("window.__marker") == 1
    assert problems == []


async def open_atlas_editor(page):
    await go(page, "team", "people")
    team = window(page, "team")
    await team.locator("[data-profile=atlas]").click()
    panel = team.locator(".inspector")
    await panel.get_by_role("button", name="Изменить агента").click()
    return panel


async def test_agent_form_keeps_active_state_when_the_model_catalog_fails(served, chromium):
    page, _ = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    saved: list[dict] = []

    async def save(route):
        saved.append(json.loads(route.request.post_data))
        await route.fulfill(status=200, content_type="application/json", body=json.dumps({**ATLAS, "version": 2}))

    await page.route(re.compile(r"/api/studio/models"), lambda route: route.abort())
    await page.route(re.compile(r"/api/studio/agents/atlas$"), save)
    panel = await open_atlas_editor(page)
    await panel.get_by_text("Каталог моделей не загрузился").wait_for()
    assert await panel.get_by_role("button", name="Повторить").count() == 1
    assert await panel.get_by_label("Активировать агента").is_checked()
    await panel.locator("button[type='submit']").click()
    await page.wait_for_function("() => !document.querySelector('.win[data-win=team] .inspector[open] form')")
    assert saved and saved[0]["active"] is True


async def test_late_agent_save_does_not_close_the_new_task_draft(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()

    async def slow_save(route):
        await asyncio.sleep(1.5)
        await route.fulfill(status=200, content_type="application/json", body=json.dumps({**ATLAS, "version": 2}))

    await page.route(re.compile(r"/api/studio/agents/atlas$"), slow_save)
    panel = await open_atlas_editor(page)
    await panel.locator("button[type='submit']").click()
    # пока сохранение агента в пути — в Офисе начат черновик новой задачи
    await go(page, "office", "tasks")
    await view(page, "tasks").locator("[data-new-task]").click()
    draft = window(page, "office").locator(".inspector")
    await draft.get_by_placeholder("Что нужно сделать?").fill("Черновик")
    await page.wait_for_function("() => !document.querySelector('.win[data-win=team] .inspector[open]')", timeout=5000)
    assert await draft.get_by_placeholder("Что нужно сделать?").input_value() == "Черновик"
    assert await page.locator("#toast").is_hidden()
    assert problems == []


@pytest.mark.parametrize("planner", [None, True])
async def test_schedule_tells_when_the_server_planner_is_off(served, chromium, planner):
    team = json.loads(json.dumps(STUDIO["team"]))
    team["plans"][0].update(trigger="daily", enabled=True, next="2026-12-14T02:00:00Z")
    if planner is not None:
        team["scheduler_enabled"] = planner
    page, problems = await open_console(chromium, served, 1280)
    await page.route(re.compile(r"/api/studio/team"), lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(team)))
    await go(page, "team", "schedule")
    content = window(page, "team").locator(".content")
    await content.get_by_role("heading", name="Расписание").wait_for()
    off = content.get_by_text("Плановые запуски на этом сервере выключены")
    if planner:
        await content.get_by_text("Следующий ·").wait_for()
        assert await off.count() == 0
    else:
        await off.wait_for()
        assert await content.get_by_text("Следующий ·").count() == 0
        await content.get_by_role("button", name="Настроить").click()
        await window(page, "team").locator(".inspector").get_by_text(
            "Плановые запуски на этом сервере выключены").wait_for()
        await page.keyboard.press("Escape")
    # запуск вручную доступен в любом случае
    await page.goto(f"{served}/console/#flows")
    await window(page, "team").get_by_role("button", name="Запустить").wait_for()
    assert problems == []


async def test_hash_follows_the_visible_app_while_a_task_card_stays_open(served, chromium):
    page, problems = await open_console(chromium, served, 1280, "#task:main:T-held")
    await page.locator("[data-card='task:main:T-held']").get_by_text("Какой домен?").first.wait_for()
    await page.locator("#bar").get_by_role("button", name="Создать").click()
    await page.locator("#popover").get_by_role("button", name="Новый агент").click()
    await window(page, "team").locator(".inspector").get_by_placeholder("Например, Ирис").wait_for()
    assert page.url.endswith("#people")
    await page.locator("#dock [data-id='broker']").click()
    await window(page, "broker").locator(".content h1").first.wait_for()
    assert page.url.endswith("#usage")
    await page.locator("#dock [data-id='team']").click()
    assert page.url.endswith("#people")
    # в Офисе карточка всё ещё открыта — адрес снова её
    await page.locator("#dock [data-id='office']").click()
    assert page.url.endswith("#task:main:T-held")
    assert problems == []


async def test_phone_lands_on_real_cards_and_labels_blockers(served, chromium):
    context = await chromium.new_context(viewport={"width": 390, "height": 844},
                                         is_mobile=True, has_touch=True, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    items = [
        {"room": "main", "task_id": f"T-{i}", "title": f"Проверка {i}", "area": "personal",
         "state": state, "state_label": state, "age_s": 30, "responsible": "Cloud",
         "holder": {"agent": "dot", "session": "Acer"} if state == "in_progress" else None}
        for i, state in enumerate(["unassigned"] * 8 + ["in_progress"] + ["blocked"] * 9)
    ]

    async def queue(route):
        rows = items if "tab=active" in route.request.url else []
        await route.fulfill(json={"items": rows, "done_day": {"all": 0}})

    await context.route("**/api/queue?*", queue)
    page = await context.new_page()
    await page.goto(f"{served}/console/#tasks")
    board = view(page, "tasks").locator(".board")
    jump = view(page, "tasks").locator(".kjump select")
    await board.locator("[data-column='new'].current").wait_for()
    assert await jump.input_value() == "new"
    assert await board.locator(".count").all_text_contents() == ["0", "8", "1", "9", "0"]
    assert await board.locator("[data-task='T-0']").evaluate("""e => {
        const r = e.getBoundingClientRect();
        return r.width > 300 && r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight
            && e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }""")
    await shot(page, "390-queue")
    await jump.select_option("work")
    work = board.locator("[data-column='work'].current")
    assert "Держит Acer (Dot)" in await work.inner_text()
    assert "Отвечает Cloud" in await work.inner_text()
    await jump.select_option("stuck")
    blocked = board.locator("[data-column='stuck'].current")
    await blocked.wait_for()
    assert await blocked.get_by_text("заблокирована", exact=True).count() == 9
    assert await no_sideways_scroll(page)
    await shot(page, "390-blocked")
    await go(page, "office", "summary")
    figures = view(page, "summary").locator("[data-figure] b")
    await figures.first.wait_for()
    assert await figures.all_text_contents() == ["8", "1", "0", "9", "0"]
    await shot(page, "390-summary")
    await context.close()


async def test_executors_distinguish_two_sessions_and_responsibility(served, chromium):
    from vera_shared.room import messages

    await tasks.claim(room="main", task_id="session-live", title="Общая задача",
                      agent="dot", session="Fixture_Local", lease_seconds=900)
    await tasks.update(room="main", task_id="session-live", agent="dot",
                       fencing_token=1, responsible="Fixture_Remote")
    await messages.post_message(room="main", message_id="from-cloud", from_agent="dot",
                                from_session="Fixture_Remote", body="test")
    await messages.post_message(room="main", message_id="from-dot", from_agent="dot",
                                from_session="Dot", body="test")
    await tasks.open_task(room="main", task_id="explicit-dot", agent="dot", paths=None,
                          title="Задача Dot", responsible="DOT")
    page, problems = await open_console(chromium, served, 375, "#executors")
    people = window(page, "team").locator('[data-studio-section="people"]')
    holder = people.locator("[data-agent='dot'][data-session='Fixture_Local']")
    assigned = people.locator("[data-agent='dot'][data-session='Fixture_Remote']")
    root = people.locator("[data-agent='dot'][data-session='']")
    panel = window(page, "team").locator(".inspector")
    named = people.locator("[data-agent='dot'][data-session='Dot']")
    await holder.wait_for()
    assert page.url.endswith("#people")
    assert await people.locator("[data-agent='dot']").count() == 4
    await holder.click()
    assert "В работе" in await panel.locator(".ag-work").inner_text()
    assert "Общая задача" in await panel.inner_text()
    assert "Устройство или облако" in await panel.inner_text()
    await page.keyboard.press("Escape")
    await named.click()
    assert "Задача Dot" in await panel.locator(".ag-work").inner_text()
    assert "Отвечает" in await panel.inner_text()
    assert "без сессии" not in await panel.inner_text()
    await shot(page, "375-explicit-dot")
    await page.keyboard.press("Escape")
    await root.click()
    assert "Общая задача" not in await panel.inner_text()
    assert await panel.locator(".ag-work").count() == 0
    await page.keyboard.press("Escape")
    await assigned.click()
    assert "Отвечает" in await panel.locator(".ag-work").inner_text()
    assert await no_sideways_scroll(page)
    await shot(page, "375-sessions")
    await panel.get_by_text("Общая задача").click()
    detail = page.locator("[data-card='task:main:session-live']")
    assert "Держит Fixture_Local (Dot)" in await detail.locator(".meta").inner_text()
    assert "Fixture_Remote" in await detail.locator(".facts").first.inner_text()
    assert problems == []


@pytest.mark.parametrize("width", [320, 375, 390])
async def test_phone_section_menu_reserves_its_own_space(served, chromium, width):
    page, problems = await open_console(chromium, served, 375, "#tasks")
    await page.set_viewport_size({"width": width, "height": 844})
    office = window(page, "office")
    menu = office.locator(".sections-menu select")
    await menu.wait_for()
    for key in OFFICE_SECTIONS:
        await menu.select_option(key)
        await view(page, key).wait_for()
        # Дожидаемся завершения горизонтального scroll-snap при переходе из меню.
        await page.wait_for_function("""key => {
            const win = document.querySelector(".win[data-win='office']");
            const side = win.querySelector("aside").getBoundingClientRect();
            const menu = win.querySelector(".sections-menu").getBoundingClientRect();
            const tab = win.querySelector("aside .selected");
            const active = tab.getBoundingClientRect();
            return tab.dataset.section === key && side.right <= menu.left && menu.right <= innerWidth &&
                active.left >= side.left - 1 && active.right <= side.right + 1;
        }""", arg=key, timeout=2000)
        if key == "sla":
            await shot(page, f"{width}-sections")
    assert problems == []


@pytest.mark.parametrize("width", list(WIDTHS))
async def test_office_people_structure_and_studio_templates(served, chromium, width):
    await tasks.claim(room="main", task_id="shared", title="Проверить отчёт",
                      agent="dot", session="Local", lease_seconds=900)
    await tasks.update(room="main", task_id="shared", agent="dot",
                       fencing_token=1, responsible="Remote")
    page, problems = await open_console(chromium, served, width)
    team = {**STUDIO["team"], "templates": {"agents": ["atlas"], "plans": ["morning"]}}
    await page.route(re.compile(r"/api/studio/team$"), lambda route: route.fulfill(json=team))
    await go(page, "team", "people")
    content = window(page, "team").locator(".content")
    await content.get_by_role("heading", name="Участники", exact=True).first.wait_for(timeout=5000)
    assert "Атлас" not in await content.inner_text()
    executors = window(page, "team").locator('[data-studio-section="people"]')
    await executors.get_by_placeholder("Найти исполнителя или задачу").wait_for()
    assert "Атлас" not in await content.inner_text()
    await executors.get_by_placeholder("Найти исполнителя или задачу").fill("Local")
    await executors.locator("[data-session=Local]").click()
    await window(page, "team").locator(".inspector").get_by_text("Проверить отчёт", exact=True).wait_for(timeout=4000)
    await shot(page, f"{width}-office-staff")
    await page.keyboard.press("Escape")
    await go(page, "team", "org")
    await content.get_by_role("heading", name="Структура по проектам").wait_for(timeout=5000)
    row = content.get_by_role("button").filter(has_text="Проверить отчёт")
    assert "Ответственный · Remote" in await row.inner_text(timeout=4000)
    assert "Исполнитель · Local" in await row.inner_text()
    assert "Атлас" not in await content.inner_text()
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-office-projects")
    await row.click()
    await page.wait_for_url("**/#task:main:shared", timeout=5000)
    await page.keyboard.press("Escape")
    for section in ("flows", "schedule", "approvals", "log", "access", "policy"):
        assert not await window(page, "team").locator(f"aside [data-section='{section}']").count()
    # Старые ссылки и шаблоны доступны и без включённых профилей.
    for section in ("flows", "schedule", "approvals", "log", "access", "assignment"):
        app = "broker" if section == "assignment" else "team"
        await page.goto(f"{served}/console/#{section}")
        node = window(page, app).locator(".content")
        await node.locator(f'[data-studio-section="{section}"] h1').first.wait_for(timeout=5000)
        assert "Атлас" not in await node.inner_text()
        assert "Утренняя планёрка" not in await node.inner_text()
    await page.goto(f"{served}/console/#policy")
    await content.get_by_text("Стартовые шаблоны Studio").click(timeout=5000)
    assert "Утренняя планёрка" in await content.inner_text()
    assert "Атлас" in await content.inner_text()
    assert problems == []


async def test_people_keeps_office_when_studio_is_down(served, chromium):
    page, _ = await open_console(chromium, served, 375)
    await page.route(re.compile(r"/api/studio/team$"), lambda route: route.fulfill(status=503, json={}))
    await go(page, "team", "people")
    content = window(page, "team").locator(".content")
    await content.get_by_text("Studio не отвечает", exact=False).wait_for(timeout=5000)
    await window(page, "team").locator('[data-studio-section="people"]').locator("[data-session=s-1]").first.wait_for()


@pytest.mark.parametrize("width", [375, 1280])
async def test_project_picker_reaches_omitted_closures(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setattr("dashboard.console.queue_view.DONE_LIMIT", 2)
    now = utc_naive_now()
    async with sqlite_db() as db:
        for n, name in enumerate(["Other", "Other", "A & B", "A & B", "A & B", None, "__none__"]):
            db.add(RoomTaskRow(room="main", task_id=f"arch-{n}", created_by="dot", project=name,
                               status="done", updated_at=now - timedelta(minutes=n + 1)))
    page, errors = await open_console(chromium, served, width, "#tasks")
    page.set_default_timeout(5000)
    board = view(page, "tasks")
    choice = board.get_by_label("Проект", exact=True)
    done = board.locator("[data-column='done']")
    await choice.select_option(label="A & B")
    await done.locator("[data-task='arch-2']").wait_for()
    assert await done.locator("[data-shown]").inner_text() == "показано 2 из 3"
    await choice.select_option(label="без проекта")
    await done.locator("[data-task='arch-5']").wait_for()
    assert await done.locator(".count").inner_text() == "1"
    await choice.select_option(label="__none__")
    await done.locator("[data-task='arch-6']").wait_for()
    await choice.select_option(label="Все проекты")
    await done.locator("[data-task='arch-0']").wait_for()
    assert await done.locator(".count").inner_text() == "7"
    assert not errors


@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_broker_owner_usage(served, chromium, width):
    """Serve the real shell locally under its HTTPS origin. No requests leave the test."""
    base, broker = "https://my.zapleo.com", "https://aib.zapleo.com"
    page = await chromium.new_page(viewport={"width": width, "height": 840}, reduced_motion="reduce")
    page.set_default_timeout(7500)
    await page.context.add_cookies([{"name": "synthetic", "value": "only-broker", "url": broker,
                                     "httpOnly": True, "secure": True, "sameSite": "Lax"}])
    errors, requests = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    period = {"first": "2026-12-01T09:00:00Z", "last": "2026-12-02T12:00:00Z"}
    one = {"requests": 5, "jobs": 2, "jobs_done": 2, "calls": 9, "subscription_runs": 2, "subscription_done": 1,
           "cost_usd": 3, "tokens_in": 9, "tokens_out": 8, "cache_read_tokens": 0}
    two = {**one, "requests": 3, "calls": 4, "cost_usd": 12}
    data = {"from": "2026-12-01", "to": "2026-12-03", "scope": "owner", "currency": "USD",
            "coverage": {"api": period, "jobs": period, "subscriptions": period},
            "total": {k: one[k] + two[k] for k in one}, "by_capability": [],
            "by_day": [{"day": "2026-12-01", **one}, {"day": "2026-12-02", **two}],
            "by_project": [{"project": "Alpha", **one}, {"project": "Beta", **two}]}

    async def intercept(route):
        url = route.request.url
        if url.startswith(broker + "/dashboard/usage"):
            requests.append((url, await route.request.all_headers()))
            if data:
                await route.fulfill(json=data, headers={"Access-Control-Allow-Origin": base,
                                                        "Access-Control-Allow-Credentials": "true"})
            else:
                await route.fulfill(status=401)
        elif not url.startswith(base + "/console/"):
            await route.abort()
        elif "/api/studio/" in url:
            await studio_api(route)
        elif "/api/stream" in url:
            await route.fulfill(status=204)
        else:
            response = await route.fetch(url=served + url[len(base):], max_redirects=0,
                                         headers={"cookie": f"{session.CONSOLE_COOKIE}={console_token()}"})
            await route.fulfill(response=response)

    await page.route("**/*", intercept)
    await page.goto(base + "/console/")
    widget = page.locator(".desk-metric").filter(has_text="API · Все проекты")
    await widget.get_by_text("12,00 $", exact=True).wait_for()
    assert "15,00 $ за месяц" in await widget.inner_text()
    assert requests[0][1]["cookie"] == "synthetic=only-broker" and requests[0][1]["origin"] == base
    assert not {"authorization", "x-admin-key", "referer"} & requests[0][1].keys()
    await shot(page, f"{width}-owner-widget")
    await widget.click()
    app = window(page, "broker")
    content = app.locator(".content")
    await content.get_by_text("Beta", exact=True).wait_for()
    assert await content.evaluate("el => el.scrollWidth <= el.clientWidth + 2")
    assert await content.locator(".br-stats strong").all_text_contents() == ["15,00 $", "13", "8", "4", "4", "2", "18", "16"]
    await content.get_by_text("Границы журналов · UTC").wait_for()
    await shot(page, f"{width}-owner-report")
    async with page.expect_download() as download:
        await content.get_by_text("Дни в CSV").click()
    path = await (await download.value).path()
    assert "subscription_done" in path.read_text() and "Beta" not in path.read_text()
    await content.get_by_text("Подписка · успехи", exact=True).click()
    await content.get_by_text("Beta", exact=True).click()
    await app.locator(".inspector").get_by_text("Успешно по подписке").wait_for()
    await app.locator(".inspector").get_by_label("Закрыть карточку").click()
    async with page.expect_request("**/dashboard/usage?from=*&to=*"):
        await content.get_by_text("7 дней", exact=True).click()
    await content.get_by_text("Вера", exact=True).click()
    await content.get_by_text("Текущие лимиты").wait_for()
    assert not await content.get_by_text("Beta", exact=True).count()
    await shot(page, f"{width}-project-report")
    data["coverage"]["subscriptions"] = {"first": None, "last": None}
    for row in (data["total"], *data["by_day"], *data["by_project"]):
        row.update(subscription_runs=0, subscription_done=0)
    await content.get_by_text("Все проекты", exact=True).click()
    await content.get_by_text("Beta", exact=True).wait_for()
    assert (await content.locator(".br-stats strong").all_text_contents())[4:6] == ["—", "—"]
    data.clear()
    await content.get_by_text("Все проекты", exact=True).click()
    await content.get_by_text("Общий отчёт недоступен.").wait_for()
    login = content.get_by_role("link", name="Войдите в AIbroker")
    assert await login.get_attribute("href") == "https://aib.zapleo.com/login"
    assert await login.get_attribute("rel") == "noopener noreferrer"
    await go(page, "office", "summary")
    await page.locator(".desk-metric").filter(has_text="API · Вера").get_by_text("1,00 $", exact=True).wait_for()
    await shot(page, f"{width}-project-widget")
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_broker_usage_and_queue(served, chromium, monkeypatch, width):
    monkeypatch.setitem(WIDTHS, width, 830)
    calls = [60, 145, 85, 210, 120, 160, 260]
    daily = [{"day": f"2026-12-0{i}", "calls": n, "tokens_in": n*120, "tokens_out": n*42,
              "cost_usd": n/50, "cache_read_tokens": n*48, "cache_hit_ratio": 0.4}
             for i, n in enumerate(calls, 1)]
    total = {k: sum(day[k] for day in daily) for k in ("calls", "cost_usd", "tokens_in", "tokens_out", "cache_read_tokens")}
    monkeypatch.setitem(STUDIO, "usage", {
        "from": "2026-12-01", "to": "2026-12-08", "total": {**total, "cache_hit_ratio": 0.4},
        "limits": {"today_usd": 5.2, "daily_cap_usd": 12, "month_usd": 20.8, "monthly_cap_usd": 60},
        "by_day": daily, "by_workflow": [{"workflow": "daily-report", **total}],
        "by_capability": [{"capability": name, "calls": n, "cost_usd": n/50, "tokens_in": n*120, "tokens_out": n*42}
                          for name, n in [("chat:smart", 480), ("chat:fast", 265), ("embedding", 137),
                                          ("transcription", 90), ("speech", 68)]],
    })
    models = [{**STUDIO["models"][0], "name": "Atlas", "id": "codex-sub/atlas"},
              {"name": "Orion", "id": "cloud/orion", "owned_by": "cloud", "capabilities": ["vision"],
               "billing_type": "api", "price": {"input_usd_per_mtok": 1, "output_usd_per_mtok": 3}},
              {"name": "Whisper", "id": "local/whisper", "owned_by": "local", "billing_type": "local",
               "capabilities": ["transcription"]}]
    monkeypatch.setitem(STUDIO, "models", models)
    job = {"agent": "atlas", "version": 2, "job_id": 45, "status": "done", "model": "Atlas",
           "created_at": "2026-12-07T08:15:00Z", "started_at": "2026-12-07T08:15:02Z",
           "completed_at": "2026-12-07T08:15:08Z", "retry_count": 1}
    monkeypatch.setitem(STUDIO, "jobs", {"jobs": [job, {**job, "job_id": 44, "status": "error"},
                                                {**job, "job_id": 43, "status": "done"}], "next_cursor": "abc_2"})
    monkeypatch.setitem(STUDIO, "jobs/45", {**job, "tokens_in": 145, "tokens_out": 31, "latency_ms": 6000})
    page, errors = await open_console(chromium, served, width, "#broker")
    page.set_default_timeout(6000)
    app = window(page, "broker")
    content = app.locator(".content")
    panel = app.locator(".inspector")
    await content.locator(".chart").wait_for()
    await shot(page, f"{width}-broker-usage")
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await content.get_by_text("Сценарии").click()
    await content.get_by_text("daily-report").wait_for()
    async with page.expect_request("**/studio/usage?start=*&end=*"):
        await content.get_by_text("7 дней", exact=True).click()
    await content.get_by_text("Даты", exact=True).click()
    await panel.locator("input").first.fill("2026-12-03")
    async with page.expect_request("**/usage?start=2026-12-03&end=2026-12-08"):
        await panel.get_by_text("Применить").click()
    async with page.expect_download() as download:
        await content.get_by_text("Дни в CSV").click()
    path = await (await download.value).path()
    assert len(path.read_text().splitlines()) == 8 and "provider_attempts" in path.read_text()
    assert "daily-report" not in path.read_text()
    await content.get_by_text("Операции", exact=True).click()
    await content.get_by_text("chat:fast", exact=True).click()
    await panel.get_by_text("Попытки у провайдеров", exact=True).wait_for()
    await panel.get_by_text("Модели для chat:fast").click()
    await content.get_by_text("Atlas", exact=True).wait_for()
    assert await content.get_by_label("Возможность").input_value() == "chat:fast"
    assert await content.locator(".record").count() == 1
    await content.get_by_text("Сбросить").click()
    await content.get_by_text("Orion", exact=True).wait_for()
    await shot(page, f"{width}-broker-models")
    await content.get_by_text("Провайдеры", exact=True).click()
    await content.get_by_role("button", name="cloud API").click()
    assert await content.get_by_label("Провайдер", exact=True).input_value() == "cloud"
    await content.get_by_text("Сбросить").click()
    await content.get_by_label("Возможность").select_option("vision")
    assert await content.locator(".record").count() == 1
    await content.get_by_text("Orion", exact=True).click()
    await panel.get_by_text("Копировать ID").wait_for()
    await panel.get_by_label("Закрыть карточку").click()
    await app.locator("[data-section=jobs]").click()
    await content.get_by_text("№45 · atlas").wait_for()
    await shot(page, f"{width}-broker-jobs")
    await content.get_by_text("№45 · atlas").click()
    await panel.get_by_text("145 / 31").wait_for()
    await panel.get_by_text("Ожидание", exact=True).wait_for()
    await panel.get_by_label("Закрыть карточку").click()
    async with page.expect_request("**/jobs?cursor=abc_2"):
        await content.get_by_text("Дальше").click()
    await content.get_by_text("Страница 2").wait_for()
    async with page.expect_request("**/jobs?status=error"):
        await content.get_by_label("Статус запуска").select_option("error")
    await content.get_by_text("Страница 1").wait_for()
    await app.locator("[data-section=pool]").click()
    await content.get_by_text("Пул ключей · 24").wait_for()
    await content.get_by_role("button", name="Управление в пульте").wait_for()
    await shot(page, f"{width}-broker-pool")
    assert await content.locator("a[rel='noopener noreferrer']").evaluate_all(
        "links => links.map(a => a.href)"
    ) == ["https://aib.zapleo.com/v1/health"]
    assert not await content.locator("iframe, a[href*='/dashboard']").count()
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    assert not errors


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_and_vera_data(served, chromium, monkeypatch, width):
    monkeypatch.setitem(STUDIO["runtime"], "hourly", 0)
    monkeypatch.setitem(STUDIO["hub"], "endpoints", [
        {"project": "Demo-Site", "title": "Endpoint X", "slug": "demo",
         "transport": "http", "enabled": True, "health": "unknown"},
        {"project": "Demo-Site", "title": "Endpoint Y", "slug": "demo-y", "transport": "http",
         "enabled": True, "health": "needs_secret", "health_at": "2026-12-17T08:00:00"},
    ])
    page, errors = await open_console(chromium, served, width)
    page.set_default_timeout(4000)
    for app in ("broker", "vera"):
        content = window(page, app).locator(".content")
        for section in STUDIO_SECTIONS[app]:
            await go(page, app, section)
            await content.locator("h1").first.wait_for()
            assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), section
            if section == "usage":
                await content.get_by_text("Нет разбивки по операциям").wait_for()
                assert await content.locator(".chart").count() == 0
            if section == "sources":
                await content.get_by_text("Без лимита").wait_for()
                await content.get_by_text("Нужен повторный вход", exact=True).wait_for()
            if section == "hublog":
                await content.get_by_text("Вызовов через хаб ещё не было", exact=False).wait_for()
            if section == "connected":
                await content.get_by_text("Demo-Site", exact=True).wait_for()
                await content.get_by_text("Нет проверки", exact=True).wait_for()
                badge = content.get_by_text("Нужен ключ", exact=True)
                assert await badge.get_attribute("title") == "needs_secret"
                assert "Снифер" not in await content.inner_text()
    assert not errors


@pytest.mark.parametrize("width", [320, 390, 1280])
async def test_department_console_roundtrip(served, chromium, monkeypatch, width):
    from dashboard.console.department import api as department_api
    from studio_kit import install_staff

    await install_staff()
    await department_api.save_grants("staff-iris", department_api.Grants(rev=0, tools=["office.queue"], documents=[]))
    monkeypatch.setitem(WIDTHS, width, 830)
    context = await chromium.new_context(viewport={"width": width, "height": 830}, reduced_motion="reduce",
                                         is_mobile=width < 500, has_touch=width < 500)
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    page = await context.new_page()
    page.set_default_timeout(5500)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/#department")
    team = window(page, "team")
    body = team.locator(".content")
    panel = team.locator(".inspector")

    async def check(section):
        await body.locator(f'[data-studio-section="{section}"] h1').wait_for()
        assert await body.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), section
        await shot(page, f"{width}-dept-{section}")

    await check("department")
    await body.get_by_text("Ирис", exact=True).click()
    for tab, content in [("Профиль", "Изменить агента"), ("Бюджет", "Сохранить бюджет"),
                         ("Обязанности", "Новая обязанность"), ("Инструменты", "Сохранить назначения"),
                         ("Контроль", "Последние решения")]:
        await panel.get_by_role("button", name=tab, exact=True).click()
        await panel.get_by_text(content, exact=True).wait_for()
        assert await panel.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), tab
    await page.keyboard.press("Escape")
    await go(page, "team", "duties")
    await check("duties")
    await body.get_by_role("button", name="Новая обязанность").click()
    await panel.get_by_placeholder("Название обязанности").fill("Проверка очереди")
    await panel.get_by_placeholder("Название события").fill("custom")
    await panel.locator("select").filter(has=page.locator('option[value="staff-iris"]')).select_option("staff-iris")
    await panel.get_by_placeholder("Что сделать и какой результат вернуть").fill("Проверь очередь и сообщи вывод")
    await panel.get_by_role("button", name="Сохранить обязанность").click()
    await body.get_by_text("Проверка очереди", exact=True).wait_for()
    await check("duties")
    await page.goto(f"{served}/console/#dispatch")
    await body.get_by_role("button", name="Отправить событие").click()
    await panel.get_by_placeholder("Название события").fill("custom")
    await panel.get_by_role("button", name="Отправить", exact=True).click()
    await body.get_by_text("Выбор исполнителя", exact=True).wait_for()
    await check("dispatch")
    await body.get_by_role("button", name="Остановить").click()
    await body.locator(".dept-event .tag").filter(has_text="Остановлено").first.wait_for()
    await page.goto(f"{served}/console/#tools")
    await check("tools")
    await page.goto(f"{served}/console/#knowledge")
    await body.get_by_role("button", name="Новый документ").click()
    await panel.get_by_placeholder("Название документа").fill("Инструкция")
    await panel.locator("textarea").fill("Первая версия")
    await panel.get_by_role("button", name="Создать документ").click()
    await body.get_by_role("button", name="Изменить").click()
    await panel.locator("textarea").fill("Вторая версия")
    await panel.get_by_role("button", name="Сохранить версию").click()
    await body.get_by_text("Версия 2", exact=True).wait_for()
    await check("knowledge")
    await body.get_by_role("button", name="История").click()
    await panel.locator("summary").filter(has_text="Версия 1").click()
    await panel.get_by_text("Первая версия", exact=True).wait_for()
    await page.keyboard.press("Escape")
    await context.route(re.compile(r"/console/api/studio/(usage|runtime)"), studio_api)
    for app in ["office", "broker", "vera"]:
        await page.locator(f"#dock [data-id='{app}']").click()
        assert await window(page, app).locator("aside").get_by_role("button", name="События агентов").count() == 0
    await page.goto(f"{served}/console/#dispatch")
    await body.get_by_label("Источник события", exact=True).wait_for()
    assert errors == []


async def test_tasks_first_paint_timeout_and_retry(served, chromium):
    page = await chromium.new_page()
    await page.goto(f"{served}/console/static/js/view.js")
    await page.evaluate("""async () => {
      const { liveView } = await import("/console/static/js/view.js");
      const { api } = await import("/console/static/js/api.js");
      const root = document.createElement("div");
      root.dataset.view = "tasks";
      document.body.replaceChildren(root);
      const timer = window.setTimeout;
      window.setTimeout = (fn, delay) => timer(fn, delay === 25000 ? 0 : delay);
      window.fetch = (_, {signal}) => new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason));
      });
      window.view = liveView(root, () => api.queue("done"), data => [document.createTextNode(data.title)]);
    }""")
    await page.locator(".load-error").wait_for(timeout=3000)
    board = page.locator("[data-view=tasks]")
    assert await board.inner_text() == "Задачи не загрузились за 25 с. Обновите доску."
    await page.evaluate("""async () => {
      window.fetch = async () => Response.json({title: "Готово"});
      await view.refresh();
    }""")
    assert await board.inner_text() == "Готово"
    await page.close()


async def test_tasks_first_paint_survives_live_updates(served, chromium):
    page = await chromium.new_page()
    await page.goto(f"{served}/console/static/js/view.js")
    result = await page.evaluate("""async () => {
      const { liveView } = await import("/console/static/js/view.js");
      const root = document.createElement("div");
      root.dataset.view = "tasks";
      document.body.append(root);
      const reads = [];
      const rendered = [];
      const view = liveView(root, () => new Promise(resolve => reads.push(resolve)), value => {
        rendered.push(value);
        const row = document.createElement("div");
        row.textContent = value;
        return [row];
      });
      const auto = () => view.refresh({ keepInput: true });
      const finish = async value => { reads.shift()(value); await Promise.resolve(); };
      auto();
      auto();
      await finish("first");
      if (root.textContent !== "first" || reads.length !== 1) return "starved";
      await finish("latest");
      auto();
      view.refresh();  // ручная смена фильтра
      await finish("stale");
      await finish("manual");
      auto();
      root.remove();
      await finish("detached");
      return [rendered, reads.length];
    }""")
    assert result == [["first", "latest", "manual"], 0]
    await page.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_background_patch_keeps_board_card_and_cursor(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": WIDTHS[width]},
                                         is_mobile=width == 375, has_touch=width == 375, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    page = await context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.add_init_script("""window.streams = [];
      window.EventSource = class extends EventTarget {
        constructor(url) { super(); this.url = url; streams.push(this); document.body.dataset.streams = streams.length; }
        emit(type, id) { this.dispatchEvent(new MessageEvent(type, {lastEventId: String(id)})); }
        close() { this.closed = true; }
      };
      window.emit = (type, id) => streams.at(-1).emit(type, id);
      window.elFor = selector => document.querySelector(selector);
    """)
    calls = []
    title = "До"
    paused = asyncio.Event()
    resume = asyncio.Event()

    async def queue(route):
        active = "tab=active" in route.request.url
        rows = [{"room": "main", "task_id": f"T-{i}", "state": "needs_owner", "asks_owner": True,
                 "project": "P", "area": "personal", "title": f"Задача {i}", "age_s": 60} for i in range(40)]
        rows[0]["task_id"] = "T-held"
        rows[1]["title"] = title
        if active and title == "Устарело":
            paused.set()
            await asyncio.wait_for(resume.wait(), 20)
        await route.fulfill(json={"items": rows if active else [], "done_day": {"all": 0}})

    async def detail(route):
        card = await (await route.fetch()).json()
        card["item"]["title"] = title
        card["events"] = [dict(card["events"][0], id=i, kind="progress", text=f"Шаг {i}") for i in range(25)]
        if title == "Закрыто":
            card["questions"] = []
        await route.fulfill(json=card)

    await page.route("**/api/queue?*", queue)
    await page.route("**/api/tasks/main/T-held", detail)
    page.on("request", lambda req: calls.append(req.url.split("/api/")[1]) if "/api/" in req.url else None)
    await page.goto(f"{served}/console/#tasks")
    board = view(page, "tasks")
    row = board.locator("[data-task=T-held]")
    await row.wait_for()
    await page.evaluate("emit('hello', 10)")
    project = board.get_by_label("Проект", exact=True)
    await project.select_option("P")
    await board.locator("select[data-value=P]").wait_for()
    # Дожидаемся первичного расчёта стрелок навигации через ResizeObserver.
    await page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done())))")
    await project.focus()
    await page.evaluate("""() => {
      window.board = elFor('.board');
      window.item = elFor('[data-task=T-held]');
      window.changes = 0;
      new MutationObserver(records => { window.changes += records.length; })
        .observe(elFor('[data-view=tasks]'), {subtree:true, attributes:true, childList:true, characterData:true});
    }""")
    calls.clear()
    async with page.expect_response("**/api/queue?tab=done"):
        await page.evaluate("emit('change', 11); emit('change', 11)")
    await page.wait_for_load_state("networkidle")
    assert sorted(calls) == ["queue?tab=active", "queue?tab=done"]
    assert await project.evaluate("el => document.activeElement === el && changes === 0 && board.isConnected")
    if width == 375:
        await board.get_by_label("Колонка доски").select_option("done")
        await board.locator("[data-column=done].current").wait_for()
        await page.evaluate("window.leftBefore = board.scrollLeft")
        assert await page.evaluate("leftBefore > 0")
    await page.evaluate("elFor('.content').scrollTop = 150")
    assert await page.evaluate("elFor('.content').scrollTop") == 150
    await row.evaluate("el => el.click()")
    card = page.locator("[data-card='task:main:T-held']")
    field = card.get_by_label("Ответ", exact=True)
    await field.fill("Черновик")
    await field.evaluate("""el => {
      window.field = el;
      el.setSelectionRange(2, 4);
      window.content = elFor('.inspector');
      content.scrollTop = 150;
      window.topBefore = content.scrollTop;
      elFor('[data-card] details').open = true;
    }""")
    assert await page.evaluate("topBefore > 0")
    title = "Устарело"
    await page.evaluate("emit('change', 12)")
    await asyncio.wait_for(paused.wait(), 8)
    title = "После"
    await page.evaluate("streams[0].onerror(); streams[0].onerror()")
    await page.locator("body[data-streams='2']").wait_for(state="attached")
    assert await page.evaluate("streams[0].closed && streams[1].url === 'api/stream?after=12'")
    async with page.expect_response("**/api/queue?tab=active"):
        await page.evaluate("emit('hello', 12); emit('resync', 14); emit('change', 14)")
    await board.locator("[data-task=T-1]").get_by_text("После", exact=True).wait_for(state="attached")
    async with page.expect_response("**/api/queue?tab=active"):
        resume.set()
    await page.wait_for_load_state("networkidle")
    assert await board.locator("[data-task=T-1] .title").inner_text() == "После"
    assert await card.locator("h1").inner_text() == "После"
    assert await field.input_value() == "Черновик"
    assert await field.evaluate("""el => el === field && document.activeElement === el &&
      el.selectionStart === 2 && el.selectionEnd === 4 && elFor('[data-card] details').open &&
      board.isConnected && item.isConnected && content.scrollTop === topBefore""")
    assert await project.input_value() == "P"
    assert page.url.endswith("#task:main:T-held")
    assert await board.locator("[data-task]").count() == 40
    assert await page.evaluate("streams.length") == 2
    # Поздний коммит с тем же курсором. Закрытый вопрос оставляет черновик для копирования.
    title = "Закрыто"
    await page.evaluate("emit('change', 14)")
    await card.get_by_role("heading", name="Закрыто", exact=True).wait_for()
    assert await field.evaluate("el => el === field && el.readOnly && el.value === 'Черновик'")
    assert await card.get_by_role("button", name="Ответить", exact=True).is_disabled()
    await page.get_by_role("button", name="Назад", exact=True).click()
    await row.wait_for()
    assert await page.evaluate("elFor('.content').scrollTop") == 150
    if width == 375:
        assert await page.evaluate("board.scrollLeft === leftBefore")
        assert await board.get_by_label("Колонка доски").input_value() == "done"
    assert errors == []
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_live_desktop_opens_updated_task_and_keeps_answer(served, chromium, width):
    page, problems = await open_console(chromium, served, width, "")
    page.set_default_timeout(9000)
    desk = page.locator("#launcher")
    await page.locator("html[data-live=online]").wait_for(state="attached")
    await desk.get_by_label("Ответ", exact=True).fill("Черновик")
    await tasks.claim(room="main", task_id="fresh", agent="dot", session="Acer", lease_seconds=900,
                      title="Новое поручение")
    feed = desk.get_by_role("list", name="События задач")
    recent = feed.get_by_role("button").filter(has_text="Задача принята").filter(has_text="Новое поручение")
    await recent.wait_for()
    assert await recent.count() == 1
    assert await desk.get_by_label("Ответ", exact=True).input_value() == "Черновик"
    await recent.click()
    await page.wait_for_url("**/#task:main:fresh")
    await page.keyboard.press("Escape")
    await go(page, "office", "summary")
    assert await desk.get_by_label("Ответ", exact=True).input_value() == "Черновик"
    await desk.get_by_role("button").filter(has_text="SLA за 24 ч").click()
    await view(page, "sla").wait_for()
    assert await window(page, "office").locator("[data-section=summary]").count() == 0
    assert problems == []


@pytest.mark.parametrize("width", [320, 375, 768, 1280])
async def test_broker_admin(served, chromium, width, monkeypatch):
    """The console session alone opens both entries, including with all old pages blocked."""
    monkeypatch.setitem(WIDTHS, width, {320: 640, 375: 740}.get(width, 840))
    context = await chromium.new_context(viewport={"width": width, "height": WIDTHS[width]}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    calls, external, errors = [], [], []
    project = {"id": 1, "name": "Atlas", "is_active": True, "daily_cost_cap_usd": 1,
               "monthly_cost_cap_usd": 38, "total_request_cap": 94, "total_requests_used": 11, "version": "0" * 64}
    connected = False

    async def intercept(route):
        url = route.request.url
        if not url.startswith(served + "/"):
            external.append(url)
            await route.fulfill(status=410)
        elif "/api/studio/broker/projects" in url:
            if not connected:
                await route.fulfill(status=503, json={"detail": "Управление лимитами пока недоступно."})
            elif route.request.method == "GET":
                await route.fulfill(json=[project])
            else:
                calls.append(route.request.post_data_json)
                if len(calls) == 1:
                    project.update(version="1" * 64, daily_cost_cap_usd=4)
                    await route.fulfill(status=409, json={"detail": "Лимиты уже изменены."})
                else:
                    project.update(calls[-1])
                    await route.fulfill(json=project)
        elif "/api/studio/" in url:
            await studio_api(route)
        else:
            await route.continue_()

    await context.route("**/*", intercept)
    page = await context.new_page()
    page.set_default_timeout(8500)
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(served + "/console/#broker-admin")
    app = window(page, "broker")
    admin = app.locator("[data-view=broker-admin]")
    await admin.get_by_text("Управление лимитами пока недоступно.").wait_for()
    assert not await admin.locator("iframe, a[href*='/dashboard']").count()
    await shot(page, f"{width}-broker-unavailable")
    connected = True
    await admin.get_by_text("Повторить").click()
    daily = admin.locator("[name=daily_cost_cap_usd]")
    await daily.fill("3.25")
    await app.locator("[data-section=pool]").click()
    await app.get_by_text("Пул ключей · 24").wait_for()
    await app.get_by_text("Управление в пульте").click()
    await daily.wait_for()
    assert await daily.input_value() == "3.25"
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-limits")
    save = admin.get_by_role("button", name="Сохранить")
    await save.click()
    await admin.get_by_text("Лимиты уже изменены.").wait_for()
    assert await daily.input_value() == "3.25" and await save.is_disabled()
    page.once("dialog", lambda dialog: dialog.accept())
    await admin.get_by_role("button", name="Обновить", exact=True).click()
    await admin.locator(".bl-feedback small").wait_for()
    assert await daily.input_value() == "4"
    await daily.fill("")
    page.once("dialog", lambda dialog: dialog.dismiss())
    await save.click()
    assert len(calls) == 1
    page.once("dialog", lambda dialog: dialog.accept())
    await save.click()
    await admin.get_by_text("Лимиты сохранены").wait_for()
    assert calls == [{"version": "0" * 64, "daily_cost_cap_usd": 3.25},
                     {"version": "1" * 64, "daily_cost_cap_usd": None, "confirm_clear": True}]
    assert await admin.get_by_role("heading", name="Проекты и лимиты").count() == 1
    assert not await admin.get_by_label("Раздел AIbroker").count()
    assert not await admin.locator("a[href*='/dashboard']").count()
    await daily.wait_for()
    assert not await admin.locator("iframe").count() and not external and not errors
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_provider_keys(served, chromium, width):
    """Add, test and disable a provider key; the typed secret is posted once and never rendered."""
    context = await chromium.new_context(viewport={"width": width, "height": WIDTHS[width]}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    secret = "sk-test-" + "z" * 24
    catalogue = [{"provider": "elevenlabs", "paid": True, "routed": True, "scopes": ["llm:speech"],
                  "models": {"speech": "elevenlabs/eleven_multilingual_v2"}, "probe": True,
                  "needs_account_id": False},
                 {"provider": "vivix", "paid": True, "routed": False, "scopes": ["llm:video"],
                  "models": {}, "probe": True, "needs_account_id": False}]
    key = {"id": 7, "provider": "elevenlabs", "label": "main", "tier": "paid", "scopes": ["llm:speech"],
           "is_active": True, "is_alive": True, "is_reserve": False, "account_id": None,
           "daily_cost_cap_usd": 2.0, "monthly_cost_cap_usd": None, "manual_req_limit": None,
           "manual_tok_limit": None, "manual_tok_in_limit": None, "manual_tok_out_limit": None,
           "daily_used": 0, "daily_cost_used_usd": 0, "monthly_cost_used_usd": 0, "total_cost_usd": 0,
           "error_count": 0, "last_error": None, "cooldown_until": None, "last_used_at": None,
           "last_alive_check_at": None, "created_at": "2026-12-18T00:00:00", "version": "0" * 64}
    keys, posts, errors = [], [], []

    async def intercept(route):
        url, method = route.request.url, route.request.method
        if not url.startswith(served + "/"):
            await route.fulfill(status=410)
        elif url.endswith("/api/studio/broker/keys/catalogue"):
            await route.fulfill(json=catalogue)
        elif "/api/studio/broker/keys" in url:
            if method == "GET":
                await route.fulfill(json=keys)
                return
            posts.append((url.rsplit("/api/studio/broker/", 1)[1], route.request.post_data_json))
            if url.endswith("/test"):
                await route.fulfill(json={"id": 7, "verdict": "alive", "http_status": 200, "hint": "",
                                          "balances": []})
            elif url.endswith("/keys"):
                keys.append(dict(key))
                await route.fulfill(json=key)
            else:
                keys[0].update(is_active=False, version="1" * 64)
                await route.fulfill(json=keys[0])
        elif "/api/studio/broker/projects" in url:
            await route.fulfill(json=[])
        elif "/api/studio/" in url:
            await studio_api(route)
        else:
            await route.continue_()

    await context.route("**/*", intercept)
    page = await context.new_page()
    page.set_default_timeout(8500)
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(served + "/console/#broker-admin")
    admin = window(page, "broker").locator("[data-view=broker-admin]")
    await admin.get_by_role("tab", name="Ключи провайдеров").click()
    await admin.get_by_text("Ключей пока нет").wait_for()
    await admin.get_by_role("button", name="Добавить ключ").click()
    await admin.get_by_label("Метка").fill("main")
    token = admin.get_by_label("Секрет ключа")
    assert await token.get_attribute("type") == "password"
    await token.fill(secret)
    await admin.get_by_label("Лимит в день, $").fill("2")
    await admin.get_by_role("button", name="Сохранить").click()
    await admin.get_by_text("Ключ добавлен", exact=False).wait_for()
    assert posts[0] == ("keys", {"provider": "elevenlabs", "label": "main", "tier": "paid",
                                 "is_reserve": False, "scopes": ["llm:speech"], "daily_cost_cap_usd": 2,
                                 "monthly_cost_cap_usd": None, "account_id": None, "manual_req_limit": None,
                                 "manual_tok_limit": None, "manual_tok_in_limit": None,
                                 "manual_tok_out_limit": None, "token": secret})
    assert secret not in await page.content()
    await admin.get_by_role("button", name="Проверить").click()
    await admin.get_by_text("Ключ работает", exact=False).wait_for()
    await admin.get_by_role("button", name="Выключить").click()
    await admin.get_by_text("Ключ выключен").wait_for()
    assert posts[-1] == ("keys/7", {"version": "0" * 64, "is_active": False})
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-keys")
    assert not errors
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_projects_and_settings(served, chromium, width):
    """Create a project, see its key once, change settings, rotate, delete; read the settings tab."""
    context = await chromium.new_context(viewport={"width": width, "height": WIDTHS[width]}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    key = "aib_prj_" + "n" * 43
    detail = {"id": 4, "name": "Nova", "is_active": True, "daily_cost_cap_usd": 0, "monthly_cost_cap_usd": None,
              "total_request_cap": None, "total_requests_used": 0, "version": "0" * 64, "owner_email": None,
              "allowed_scopes": ["llm:chat"], "self_signup": False, "created_at": "2026-12-18T00:00:00"}
    facts = {"version": "9.1", "public_host": "aib.zapleo.com", "global_daily_cap_usd": 20,
             "usage_retention_days": 120, "project_scopes": ["llm:chat", "llm:embed", "llm:agent"]}
    projects, posts, errors = [], [], []

    async def intercept(route):
        url, method = route.request.url, route.request.method
        path = url.split("/api/studio/broker/", 1)[-1]
        if not url.startswith(served + "/"):
            await route.fulfill(status=410)
        elif path == "settings":
            await route.fulfill(json=facts)
        elif "/api/studio/broker/projects" in url:
            if method == "GET":
                await route.fulfill(json=projects if path == "projects" else detail)
                return
            posts.append((path, route.request.post_data_json))
            if path == "projects":
                projects.append(detail)
                await route.fulfill(json={"project": detail, "key": key})
            elif path.endswith("/settings"):
                detail.update(posts[-1][1], version="1" * 64)
                await route.fulfill(json=detail)
            elif path.endswith("/rotate-key"):
                detail.update(version="2" * 64)
                await route.fulfill(json={"project": detail, "key": key.replace("n", "r")})
            else:
                projects.clear()
                await route.fulfill(json={"deleted": 4})
        elif "/api/studio/" in url:
            await studio_api(route)
        else:
            await route.continue_()

    await context.route("**/*", intercept)
    page = await context.new_page()
    page.set_default_timeout(8500)
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(served + "/console/#broker-admin")
    admin = window(page, "broker").locator("[data-view=broker-admin]")
    await admin.get_by_text("Проектов пока нет").wait_for()
    await admin.get_by_role("button", name="Новый проект").click()
    await admin.get_by_label("Название", exact=True).fill("Nova")
    await admin.get_by_label("Лимит в день, $").fill("0")
    await admin.get_by_role("button", name="Сохранить").click()
    shown = admin.get_by_label("Ключ проекта")
    await shown.wait_for()
    assert await shown.input_value() == key
    assert posts[0] == ("projects", {"name": "Nova", "owner_email": None, "allowed_scopes": ["llm:chat", "llm:embed"],
                                     "daily_cost_cap_usd": 0, "monthly_cost_cap_usd": None, "total_request_cap": None})
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-project-key")
    await admin.get_by_role("button", name="Готово").click()
    await admin.get_by_text("выдан", exact=False).wait_for()
    assert key not in await page.content()
    await admin.get_by_role("button", name="Настройки проекта").click()
    await admin.get_by_label("Почта владельца").fill("owner@example.com")
    await admin.get_by_role("button", name="Сохранить").click()
    await admin.get_by_text("Настройки проекта сохранены").wait_for()
    assert posts[-1] == ("projects/4/settings", {"version": "0" * 64, "owner_email": "owner@example.com"})
    page.once("dialog", lambda dialog: dialog.accept())
    await admin.get_by_role("button", name="Новый ключ").click()
    await admin.get_by_label("Ключ проекта").wait_for()
    assert posts[-1] == ("projects/4/rotate-key", {"version": "1" * 64})
    await admin.get_by_role("button", name="Готово").click()
    await admin.get_by_role("button", name="Удалить проект").click()
    await admin.get_by_label("Название для подтверждения").fill("Nova")
    await admin.get_by_role("button", name="Удалить", exact=True).click()
    await admin.get_by_text("Проект «Nova» удалён").wait_for()
    assert posts[-1] == ("projects/4/delete", {"version": "2" * 64})
    await admin.get_by_role("tab", name="Настройки").click()
    await admin.get_by_text("v9.1").wait_for()
    assert await admin.locator("a[href='https://aib.zapleo.com/docs']").count() == 1
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-settings")
    assert not errors
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_runs_explorer(served, chromium, width):
    """All projects' requests: filter, open a card, export the same filters as CSV."""
    context = await chromium.new_context(viewport={"width": width, "height": WIDTHS[width]}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    run = {"ref": "job-12", "request_id": "job-12", "created_at": "2026-12-18T10:00:00Z", "is_job": True,
           "is_agent": False, "state": "failed", "tries": 2, "project_id": 1, "project": "stepan",
           "workflow": None, "capability": "chat:deep", "provider": "groq", "model": "llama", "model_served": None,
           "key_label": "k2", "tokens_in": 10, "tokens_out": 5, "cache_read_tokens": 0, "cache_write_tokens": 0,
           "cost_usd": 0.01, "billing": None, "wait_ms": 5, "latency_ms": 900, "job_retries": 1,
           "job_error": "all providers failed", "labels": {}, "http_status": 500, "error_kind": "X",
           "error_label": "Ошибка провайдера"}
    filters = {"projects": [{"id": 1, "name": "stepan"}, {"id": 2, "name": "vera"}], "providers": ["groq"],
               "capabilities": ["chat:deep"], "workflows": [], "statuses": ["ok", "failed", "pending"],
               "kinds": ["job", "direct", "agent"], "queue": {"by_status": {"pending": 3}, "failed_24h": 1}}
    card = {"summary": run, "job": {"id": 12, "capability": "chat:deep", "status": "error", "retry_count": 1,
                                    "created_at": "2026-12-18T10:00:00Z", "started_at": None, "completed_at": None,
                                    "error_message": "all providers failed"},
            "attempts": [{"id": 9, "created_at": "2026-12-18T10:00:01Z", "provider": "groq", "model": "llama",
                          "model_served": None, "key_label": "k2", "capability": "chat:deep", "workflow": None,
                          "status": "error", "http_status": 500, "error_kind": "X", "error_label": "Сбой",
                          "tokens_in": 10, "tokens_out": 5, "cache_read_tokens": 0, "cache_write_tokens": 0,
                          "cost_usd": 0.01, "latency_ms": 900}]}
    lists, errors = [], []

    async def intercept(route):
        url = route.request.url
        if not url.startswith(served + "/"):
            await route.fulfill(status=410)
        elif "/api/studio/broker/runs/filters" in url:
            await route.fulfill(json=filters)
        elif "/api/studio/broker/runs/job-12" in url:
            await route.fulfill(json=card)
        elif "/api/studio/broker/runs?" in url:
            lists.append(url.split("?", 1)[1])
            await route.fulfill(json={"runs": [run], "page": 0, "page_size": 50, "has_more": True})
        elif "/api/studio/broker/projects" in url:
            await route.fulfill(json=[])
        elif "/api/studio/" in url:
            await studio_api(route)
        else:
            await route.continue_()

    await context.route("**/*", intercept)
    page = await context.new_page()
    page.set_default_timeout(8500)
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(served + "/console/#broker-admin")
    admin = window(page, "broker").locator("[data-view=broker-admin]")
    await admin.get_by_role("tab", name="Запросы").click()
    await admin.get_by_text("job-12 · stepan").wait_for()
    assert "range=7d" in lists[0] and "tz=" in lists[0]
    await admin.get_by_label("Проект").select_option("2")
    await admin.get_by_role("button", name="Дальше").click()
    await page.wait_for_function("() => true")
    await admin.get_by_text("Страница 2").wait_for()
    assert "project=2" in lists[-1] and "page=1" in lists[-1]
    href = await admin.get_by_role("link", name="CSV").get_attribute("href")
    assert href.startswith("api/studio/broker/runs.csv?") and "project=2" in href and "page" not in href
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-runs")
    await admin.get_by_text("job-12 · stepan").click()
    await admin.get_by_text("Задача очереди №12").wait_for()
    await admin.get_by_text("ключ k2", exact=False).wait_for()
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-run-card")
    await admin.get_by_role("button", name="К списку").click()
    await admin.get_by_text("Страница 2").wait_for()
    await admin.get_by_role("button", name="Ждут").click()
    await admin.get_by_text("Страница 1").wait_for()
    assert "type=job" in lists[-1] and "status=pending" in lists[-1]
    assert not errors
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_subscriptions_holds_audit(served, chromium, width):
    """Re-login a subscription (the code is typed once, never rendered), then holds and the audit log."""
    context = await chromium.new_context(viewport={"width": width, "height": WIDTHS[width]}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    code = "http://127.0.0.1:1455/auth/callback?code=only-once-777"
    account = {"provider": "codex-sub", "account_id": "owner", "name": "GPT_ZAPO", "app": "Codex", "email": None,
               "plan": "plus", "state": "logged_out", "reason": "not logged in", "checked_at": None, "session": None}
    waiting = {"id": 5, "state": "awaiting_user", "message": None, "active": True, "wants_code": True,
               "verify_url": "https://auth.openai.com/authorize?x=1", "updated_at": "2026-12-18T10:00:00Z"}
    posts, errors = [], []

    async def intercept(route):
        url, method = route.request.url, route.request.method
        if not url.startswith(served + "/"):
            await route.fulfill(status=410)
        elif "/api/studio/broker/subscriptions" in url:
            if method == "GET":
                await route.fulfill(json=[account])
                return
            posts.append((url.split("/api/studio/broker/", 1)[1], route.request.post_data_json))
            if url.endswith("/owner/login"):
                account["session"] = waiting
            else:
                account.update(state="ok", session={**waiting, "state": "code_submitted", "wants_code": False,
                                                    "verify_url": None, "active": True})
            await route.fulfill(json=account["session"])
        elif "/api/studio/broker/holds" in url:
            await route.fulfill(json={"age_hours": 72, "total_usd": 0.4, "holds": [
                {"ref": "r-1", "job_id": "7", "project_id": 1, "project": "Atlas", "kind": "video",
                 "model": "vivix/v1", "amount_usd": 0.4, "since": "2026-12-01T00:00:00Z", "provider_ref": "vx-9",
                 "aged": True, "undetermined": False, "guidance": "Проверьте вызов в счёте провайдера."}]})
        elif "/api/studio/broker/audit" in url:
            before = "before=" in url
            await route.fulfill(json={"entries": [{"id": 3 if before else 9, "actor": "console:owner",
                                                   "action": "key.test" if before else "key.edit",
                                                   "target": "groq/main", "metadata": {"key_id": 1}, "ip": None,
                                                   "created_at": "2026-12-18T10:00:00Z"}],
                                      "next_before": None if before else 9})
        elif "/api/studio/broker/projects" in url:
            await route.fulfill(json=[])
        elif "/api/studio/" in url:
            await studio_api(route)
        else:
            await route.continue_()

    await context.route("**/*", intercept)
    page = await context.new_page()
    page.set_default_timeout(8500)
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(served + "/console/#broker-admin")
    admin = window(page, "broker").locator("[data-view=broker-admin]")
    await admin.get_by_role("tab", name="Подписки").click()
    await admin.get_by_text("Вход потерян").wait_for()
    page.once("dialog", lambda dialog: dialog.accept())
    await admin.get_by_role("button", name="Войти заново").click()
    link = admin.get_by_role("link", name="Открыть страницу входа")
    await link.wait_for()
    assert await link.get_attribute("rel") == "noopener noreferrer"
    field = admin.get_by_label("Адрес страницы 127.0.0.1:1455")
    assert await field.get_attribute("type") == "password"
    await field.fill(code)
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-subscriptions")
    await admin.get_by_role("button", name="Войти", exact=True).click()
    await admin.get_by_text("Вход в порядке").wait_for()
    assert posts == [("subscriptions/codex-sub/owner/login", {}), ("subscriptions/login/5/code", {"code": code})]
    assert "only-once-777" not in await page.content()
    await admin.get_by_role("tab", name="Неясные холды").click()
    await admin.get_by_text("Оценка, не сверено", exact=True).wait_for()
    await shot(page, f"{width}-broker-holds")
    await admin.get_by_role("tab", name="Аудит").click()
    await admin.get_by_text("key.edit").wait_for()
    await admin.get_by_role("button", name="Ещё").click()
    await admin.get_by_text("key.test").wait_for()
    assert await admin.get_by_role("button", name="Ещё").is_hidden()
    assert await admin.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-broker-audit")
    assert not errors
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_activity_boundaries_and_hidden_studio(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    page.set_default_timeout(9000)
    now = "2026-12-16T10:00:00"
    task = {"room": "main", "task_id": "demo", "title": "Проверить макет страницы"}
    sample = {"verified": True, "remaining_percent": 64, "measured_at": now,
              "resets_at": "2026-12-16T12:00:00Z"}
    subscription = {"verified": True, "reference": "shared", "label": "Демонстрация",
                    "limits": {"window": sample, "week": {**sample, "remaining_percent": 12}}}
    base = {"principal": "test", "label": "Север", "last_seen_at": now, "status": "enrolling",
            "runtime": "CLI", "claimed_projects": [], "verified_projects": [], "machine": "Ноутбук",
            "account": "test", "reference": "a", "quota_report": "low"}
    person = {"agent": "test", "session": "Север", "tasks": [task], "assigned": [], "online": True,
              "done_7d": 0, "last_seen_at": "2026-12-16T09:58:01", "registration_reference": "a"}
    data = {
        "generated_at": now,
        "executors": [person, {**person, "registration_reference": None, "session": "Запад",
                               "last_seen_at": "2026-12-16T09:58:00"}],
        "registrations": [
            {**base, "configured_model": "gpt-5.2", "model_served": "gpt-5.1", "run_id": "test",
             "response_evidence": {"source": "response", "run_id": "test"}, "subscription": subscription},
            {**base, "reference": "b", "label": "Восток", "machine": "Облако", "quota_report": None,
             "configured_model": "gpt-5.2", "model_served": "gpt-4.1", "run_id": "test",
             "response_evidence": {"source": "response", "run_id": "other"}, "subscription": subscription},
            {**base, "reference": "e", "label": "Юг", "configured_model": "claude-sonnet-4-5",
             "subscription": {**subscription, "reference": "second", "label": "Резерв",
                              "limits": {"window": {**sample, "verified": False},
                                         "week": {**sample, "resets_at": now}}}},
            {**base, "reference": "f", "label": "Студия", "model_family": "Новая",
             "configured_model": "Codex", "subscription": {**subscription, "verified": False}},
            {**base, "reference": "c", "status": "offline"},
            {**base, "reference": "d", "last_seen_at": "2026-12-16T09:55:00"},
            {**base, "reference": "g", "label": "e0-smoke-a", "status": "offline"},
            {**base, "reference": "h", "label": "Давний", "last_seen_at": "2026-12-01T10:00:00"},
        ],
    }
    await page.route(re.compile("/api/overview$"), lambda route: route.fulfill(json=data))
    await page.route(re.compile("/api/studio/team$"), lambda route: route.fulfill(
        json={**STUDIO["team"], "agents": [{**ATLAS, "active": False}]}))
    await page.goto(f"{served}/console/?agents=1#department")
    team = window(page, "team")
    content = team.locator(".content")
    await content.locator(".ag-card").first.wait_for()
    assert await content.locator(".ag-card").count() == 5
    assert await content.locator(".ag-account").count() == 4
    assert await content.locator(".ag-family").count() == 4
    assert await content.locator("[data-pulse=lost]").count() == 1
    assert await content.locator(".ag-spec .ag-changed").inner_text() == "gpt-5.1"
    assert await content.locator("meter").count() == 2
    assert await content.locator(".ag-unknown").count() == 0
    copy = (await content.inner_text()).replace("\xa0", " ")
    for word in ("Север", "Восток", "64%", "Сброс", "Самоотчёт", "Ответила фактически",
                 "OpenAI", "Anthropic", "Новая", "Модель не сообщена", "Лимит меньше 15% · 1",
                 "Проверить макет страницы", "Подписка не подтверждена", "ещё не измерялся", "2 мин", "5 мин"):
        assert word in copy
    for word in ("Нет данных", "Учётка Офиса", "Не подтверждён", "Семейство не указано", "Скрыто в архиве"):
        assert word not in copy
    assert "Запад" in copy and "Атлас" not in copy and "gpt-4.1" not in copy and "Codex" not in copy
    assert await team.locator("aside [data-section]").evaluate_all(
        "items => items.map(x => x.dataset.section)") == ["department", "disconnected", "people", "org", "duties"]
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-activity")
    await content.locator(".ag-card").first.scroll_into_view_if_needed()
    await shot(page, f"{width}-models")
    await content.locator("[data-session='Север']").click()
    await team.locator(".inspector").get_by_text("Паспорт сессии").wait_for()
    await page.keyboard.press("Escape")
    await go(page, "team", "disconnected")
    await content.locator("[data-pulse=offline]").first.wait_for()
    assert await content.locator("[data-pulse=lost]").count() == 0
    assert await content.locator("[data-pulse=offline]").count() == 2
    assert await content.locator("[data-pulse=live]").count() == 0
    assert "e0-smoke-a" not in await content.inner_text()
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-disconnected")
    await content.get_by_role("button", name="Показать архив").click()
    await content.get_by_text("e0-smoke-a").wait_for()
    assert await content.locator("[data-pulse=offline]").count() == 4
    await content.get_by_role("button", name="Скрыть архив").click()
    await content.get_by_text("e0-smoke-a").wait_for(state="detached")
    await go(page, "team", "duties")
    await content.get_by_role("heading", name="Роли и дежурства").wait_for()
    assert await content.locator(".ag-roles article").count() == 6
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    assert await content.locator(".ag-roles .copy > span").evaluate_all(
        "rows => rows.every(e => e.scrollWidth <= e.clientWidth + 1)")
    await shot(page, f"{width}-roles")
    await content.get_by_role("button", name="Память Веры").click()
    await page.wait_for_url("**#sources")
    assert not problems
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_empty_broker_sections(served, chromium, monkeypatch, width):
    monkeypatch.setitem(STUDIO, "team", {**STUDIO["team"], "agents": [], "plans": []})
    monkeypatch.setitem(STUDIO, "jobs", {"jobs": [], "more": False})
    page, errors = await open_console(chromium, served, width, "#assignment")
    writes = []
    page.on("request", lambda req: writes.append(req.method) if req.method != "GET" else None)
    try:
        app = window(page, "broker")
        content = app.locator(".content")
        await content.get_by_text("Нет профилей Vera Studio").wait_for()
        assert "исполнители Офиса" in await content.inner_text()
        await shot(page, f"{width}-broker-no-profiles")
        await content.get_by_role("button", name="Создать профиль").click()
        panel = app.locator(".inspector")
        await panel.get_by_role("button", name="Создать агента", exact=True).wait_for()
        await panel.get_by_label("Закрыть карточку").click()
        await content.get_by_role("button", name="Участники", exact=True).click()
        await window(page, "team").get_by_role("heading", name="Участники", exact=True).first.wait_for()
        await go(page, "broker", "jobs")
        await content.get_by_text("В Vera Studio ещё нет запусков").wait_for()
        assert not await content.locator(".br-stats, a[href*='/dashboard']").count()
        assert "На странице" not in await content.inner_text()
        assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
        await shot(page, f"{width}-broker-no-jobs")
        await content.get_by_role("button", name="Открыть расходы").click()
        await content.get_by_role("heading", name="Расходы API", exact=True).wait_for()
        assert not writes and not errors
    finally:
        await page.context.close()
