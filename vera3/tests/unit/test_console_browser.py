"""Пульт Vera OS в настоящем Chromium на 375/768/1280: док, одно окно с разделами, Офис и окна Studio.

Без Chromium тест пропускается; `CONSOLE_E2E=1` (отдельный job CI) делает пропуск ошибкой.
Снимки экрана пишутся в `CONSOLE_SHOTS`, если переменная задана. Ответы `api/studio/*`
(Брокер, Вера, Агенты) подменяются в браузере: здесь проверяется только интерфейс.
"""
from __future__ import annotations

import asyncio
import contextlib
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
from financier_support import create_tables
from question_kit import for_the_owner
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_events import RoomEventSubscriptionRow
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
    "broker/providers": {
        "providers": [{"provider": "gemini", "total": 24, "alive": 23, "keys": [
            {"id": 1, "label": "Gemini fixture", "status": "alive", "provider": "gemini"},
        ]}],
        "catalogue": [{"provider": "gemini", "scopes": ["llm:chat"], "default_scope": "llm:chat"}],
    },
    "broker/requests": {"items": [], "next_page": None},
    "broker/requests/queue": {"by_status": {}, "failed_24h": 0},
    "broker/holds": {"items": [], "next_page": None, "total_amount": "0"},
    "broker/audit": {"items": [], "next_before": None},
    "broker/settings": {"version": "broker-fixture", "scopes": ["llm:chat"]},
    "broker/subscriptions": {"accounts": []},
    "broker/queues": [],
    "runtime": {"paused": False, "hourly": 10, "sources": [
        {"key": "gmail", "title": "Почта", "how": "Пример", "state": "connected", "connected": True, "broken": False},
        {"key": "zalo_personal", "title": "Личный Zalo", "how": "", "state": "expired", "connected": False, "broken": True}]},
    "hub": {"endpoints": [], "members": [], "events": []},
    "settings": [{"key": "backfill_max_per_hour", "label": "Лимит", "value": "10", "unit": "в час",
                  "kind": "int", "default": "10"}],
}
STUDIO_SECTIONS = {
    "broker": ["usage", "pool", "models", "assignment", "broker-requests", "broker-subscriptions"],
    "vera": ["sources", "processing"],
    "team": ["agents-live", "schedule", "log"],
}
OFFICE_SECTIONS = ["inbox", "tasks", "connectors", "agent-access", "office-journal"]
SEARCH_READS = ["overview", "queue"]
CONNECTOR_READS = ["connectors", "sites/cloudflare", "duet-wake", "dot-subscription",
                   "hub/status", "vera/hub/admin"]


class LateConnectors:
    """Сервер отвечает на чтение «Коннекторов» после выхода: экран ещё грузится, а вход отозван.

    Без выхода чтение ждёт `HOLD` секунд. Ответ на выход уходит после ответа экрану, даже если
    выход опередил его запрос: иначе перезагрузка страницы скрыла бы гонку. Чтение одно: шесть
    задержанных заняли бы все соединения браузера, и сам выход встал бы в очередь за ними.
    """

    READ = "/console/api/duet-wake"
    HOLD = 2.0

    def __init__(self, app):
        self.app = app
        self.signed_out = asyncio.Event()
        self.answered = asyncio.Event()

    async def __call__(self, scope, receive, send):
        path = scope.get("path")
        if path == "/console/logout":
            async def last(message):
                self.signed_out.set()
                await self.answered.wait()
                await send(message)

            await self.app(scope, receive, last)
        elif path == self.READ:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.signed_out.wait(), self.HOLD)
            await self.app(scope, receive, send)
            self.answered.set()
        else:
            await self.app(scope, receive, send)


@pytest_asyncio.fixture
async def served(sqlite_db, monkeypatch, request) -> AsyncIterator[str]:
    await create_tables()  # на проде журналы Финансиста есть всегда
    # "unseeded": тест с закреплённым «сейчас» кладёт свои строки, живые часы ему не подмешиваем
    if getattr(request, "param", None) != "unseeded":
        await seed_tasks()
        await seed_guard_hit()
    application = console_app()
    if getattr(request, "param", None) == "retired":
        from dashboard.console.legacy_pages import RetiredPages

        application.add_middleware(RetiredPages)
    if getattr(request, "param", None) == "late-connectors":
        application.add_middleware(LateConnectors)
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
        plain = browser.new_context

        async def with_portraits(**options):
            context = await plain(**options)
            await context.route("**/console/library/avatars/**", portrait)
            return context

        browser.new_context = with_portraits
        yield browser
        # A mocked request may still be in flight: its handler must not fail on the closed browser.
        for context in browser.contexts:
            for page in context.pages:
                await page.unroute_all(behavior="ignoreErrors")
        await browser.close()


async def portrait(route) -> None:
    """Портреты лежат вне репозитория: в тестах вместо файла простая фигура."""
    await route.fulfill(content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 9 9">'
                        '<circle cx="4.5" cy="3.5" r="2" fill="#fff"/></svg>')


async def studio_api(route) -> None:
    path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
    if route.request.method == "POST" and path == "tasks":
        body = {"room": "main", "task_id": "T-free", "created": True}
    else:
        body = STUDIO.get(path, {})
    await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))


def errors_of(page) -> list[str]:
    """Ошибки консоли и страницы, которые вкладка покажет с этого момента."""
    problems: list[str] = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    return problems


async def open_console(browser, base: str, width: int, fragment: str = "#summary"):
    context = await browser.new_context(viewport={"width": width, "height": WIDTHS[width]},
                                        reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(),
                                "url": base}])
    await context.route(re.compile(r"/console/api/studio/"), studio_api)
    page = await context.new_page()
    problems = errors_of(page)
    page.set_default_timeout(11000)
    await page.goto(f"{base}/console/{fragment}", wait_until="domcontentloaded")
    return page, problems


async def scroll_to(page, selector: str) -> None:
    """Блоки ниже экрана не читаются, а полотно Офиса над ними растёт, пока загружается: ждём его и прокручиваем."""
    await page.locator("#launcher .vo-office [data-vo-station]").first.wait_for(state="attached")
    await page.wait_for_function("() => !document.querySelector('#launcher .vo-office [data-state=loading]')")
    await page.locator(selector).first.scroll_into_view_if_needed()


async def shot(page, name: str) -> None:
    if folder := os.environ.get("CONSOLE_SHOTS"):
        await page.screenshot(path=str(Path(folder) / f"{name}.png"))


@contextlib.asynccontextmanager
async def answers(page, paths: list[str]):
    """Действие внутри блока закончено, когда на каждое чтение `api/<path>` пришёл ответ."""
    async with contextlib.AsyncExitStack() as waits:
        for path in paths:
            await waits.enter_async_context(page.expect_response(
                lambda r, end=f"/console/api/{path}": r.request.method == "GET"
                and r.url.split("?")[0].endswith(end)))
        yield


async def open_connectors(page) -> None:
    """«Коннекторы» через поиск, вместе с данными.

    Экран грузится лениво: рамка видна раньше, чем уходят его запросы. Выход сразу отзывает
    вход, и запрос, дошедший до сервера позже, получает 401. Поэтому ждём сами ответы.
    """
    async with answers(page, SEARCH_READS + CONNECTOR_READS):
        await page.keyboard.press("Control+k")
        search = window(page, "office").locator(".inspector")
        await search.get_by_role("searchbox").fill("Коннекторы")
        await search.get_by_role("button", name="Офис · Коннекторы").click()
        await view(page, "connectors").wait_for()


async def sign_out(page) -> None:
    await page.locator("#bar .brand").click()
    await page.locator("#popover").get_by_role("button", name="Выйти", exact=True).click()


async def no_sideways_scroll(page) -> bool:
    return await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def window(page, app: str):
    return page.locator(f".win[data-win='{app}']")


def view(page, section: str):
    if section == "summary":
        return page.locator("#launcher [data-view=summary]")
    return page.locator(f".win[data-win='office'] [data-view='{section}']")


async def open_connector(page, key: str):
    """Карточка подключения из строки «Коннекторов»: щелчок по строке, ответ — тело карточки."""
    await view(page, "connectors").locator(f".cn-row[data-key='{key}'] .cn-open").click()
    panel = window(page, "office").locator(f".inspector [data-connector='{key}']")
    await panel.wait_for()
    return panel


async def go(page, app: str, section: str) -> None:
    """Кнопка приложения в доке, затем раздел в боковой панели окна."""
    if section == "summary":
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await page.locator("#launcher").wait_for()
        return
    await page.locator(f"#dock [data-id='{app}']").click()
    pane = window(page, app)
    parent = await page.evaluate("async key => (await import('./static/js/apps.js')).parentOf(key)", section)
    direct = pane.locator(f"aside [data-section='{section}']")
    if parent == section or await direct.is_visible():
        await direct.click()
    else:
        await pane.locator(f"aside [data-section='{parent}']").click()
        await pane.locator(f"[data-tab='{section}']").click()
    assert await pane.is_visible()


async def open_directory(page, term: str = ""):
    """Поиск по всем агентам в едином каталоге."""
    await page.evaluate("location.hash = 'agents-live'")
    directory = window(page, "team").locator(".ag-directory")
    await directory.wait_for()
    await directory.get_by_role("searchbox", name="Поиск агентов").fill(term)
    return directory


async def open_legacy_team(page, section: str) -> None:
    await page.evaluate("section => { location.hash = section; }", section)
    if section == "approvals":
        await view(page, "inbox").wait_for()
    elif section in {"policy", "log"}:
        target = "agents-live" if section == "policy" else section
        await window(page, "team").locator(f'[data-view="{target}"]').wait_for()
    else:
        await window(page, "team").locator(f'[data-studio-section="{section}"]').wait_for()


@pytest.mark.parametrize("width", [375, 1280])
async def test_listener_before_pairing(served, chromium, sqlite_db, width):
    from dashboard.console.studio_team import state

    await state.put("connector", "listener", {"seen": state.clock()})
    page, errors = await open_console(chromium, served, width, "#inbox")
    page.set_default_timeout(7000)
    writes = []
    page.on("request", lambda r: writes.append(r.method) if r.method != "GET" else None)
    await go(page, "office", "connectors")
    section = view(page, "connectors")
    await section.locator(".cn-row[data-key='listener']").get_by_text("Подключён", exact=True).wait_for()
    card = await open_connector(page, "listener")
    await card.get_by_text("На связи.", exact=True).wait_for()
    await card.get_by_text("Имя устройства появится после подтверждения установки.").wait_for()
    await card.get_by_text("Подробнее", exact=True).click()
    await card.locator("dt").get_by_text("Последняя связь", exact=True).wait_for()
    assert not await card.get_by_text("Клиент на связи", exact=False).count()
    await card.get_by_text("Устройство не подтверждено", exact=True).wait_for()
    assert not await card.get_by_text("Подтверждено владельцем").count()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-listener-online")
    await card.get_by_role("button", name="Подтвердить устройство").click()
    await card.locator("form code").filter(has_text="--device-code").wait_for()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await card.evaluate("el => el.scrollWidth <= el.clientWidth")
    await card.get_by_role("button", name="Отмена").click()
    await card.get_by_role("button", name="Подтвердить устройство").wait_for()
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
    office = window(page, "office")
    panel = office.locator(".inspector")

    async def close():
        await office.get_by_role("button", name="Закрыть карточку").click()

    await section.get_by_text("Нет привязки к пульту", exact=True).wait_for()
    first, second = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()

    async def submit(key):
        form = panel.locator(".connector-form")
        await form.get_by_label("Код установки").fill(approval(key)["code"])
        await form.get_by_label("Имя устройства").fill("Demo")
        await form.get_by_label("Модель").fill("Notebook")
        await form.get_by_text("Подтвердить устройство").click()
        await form.wait_for(state="detached")
        await panel.get_by_text("Ждём сигнал.", exact=True).wait_for()
        reply = await page.request.post(served + "/console/listener/signal", data=proof(key))
        assert reply.status == 204
        await panel.get_by_role("button", name="Проверить", exact=True).click()
        await panel.get_by_text("Ждём сигнал.", exact=True).wait_for(state="detached")

    card = await open_connector(page, "listener")
    for key, begin in ((first, "Подтвердить устройство"), (second, "Добавить ещё Listener")):
        await panel.get_by_role("button", name=begin).click()
        await submit(key)
    await close()
    cards = section.locator('.cn-row[data-key^="listener-"]')
    assert await cards.count() == 2
    assert len(set(await cards.locator("b").all_text_contents())) == 2
    selected = await cards.first.get_attribute("data-key")
    card = await open_connector(page, selected)
    await card.get_by_text("Подробнее", exact=True).click()
    await card.get_by_text("Подтверждено владельцем").wait_for()
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await card.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-listener-devices")
    await card.get_by_text("Переименовать").click()
    await card.get_by_label("Имя устройства").fill("Office")
    await card.get_by_text("Сохранить название").click()
    await panel.get_by_role("heading", name="Listener · Office").wait_for()
    await card.get_by_role("button", name="Отключить", exact=True).click()
    await card.locator("form").get_by_role("button", name="Отключить", exact=True).click()
    await card.locator(".cn-status").get_by_text("Выключен", exact=True).wait_for()
    assert await cards.get_by_text("Подключён", exact=True).count() == 1
    await card.get_by_text("Переподключить").click()
    from dashboard.console.listener_devices import device_id

    target = first if selected.endswith(device_id(approval(first)["code"])) else second
    await submit(target)
    assert await cards.locator(".cn-status").all_text_contents() == ["Подключён", "Подключён"]
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_multiple_whatsapp_accounts(served, chromium, sqlite_db, monkeypatch, width):
    from dashboard.console import whatsapp
    from test_inbox_dispatch import add, event

    calls = []
    primary = {"id": "primary", "name": "Основной", "revision": "a"*24, "state": "connected", "linked": True}
    accounts = [primary]

    async def receiver(action, **body):
        if action == "status":
            return {"state": "connected", "linked": True, "accounts": accounts}
        calls.append(action)
        if action == "start":
            assert body["name"] == "Рабочий" and body["id"] != "primary" and body["session"]
            accounts.append({**primary, "name": body["name"], "id": body["id"], "revision": "b"*24})
            return {"state": "connected", "linked": True}
        assert action == "disconnect" and body["revision"] == "b"*24 and body["id"] == accounts[1]["id"]
        accounts[1].update(state="new", linked=False)
        return {"state": "new", "linked": False, "check_phone": False}

    monkeypatch.setenv("WA_SOCKET", "/fixture")
    monkeypatch.setattr(whatsapp, "call", receiver)
    page, errors = await open_console(chromium, served, width, "#connectors")
    page.set_default_timeout(8000)
    section = view(page, "connectors")
    panel = await open_connector(page, "whatsapp")
    await panel.get_by_role("button", name="Добавить ещё WhatsApp").click()
    start = panel.get_by_role("button", name="Показать QR-код")
    await start.click()
    await panel.get_by_label("Имя аккаунта").fill("Рабочий")
    assert not calls
    assert not await panel.get_by_text("Введите имя.", exact=False).count()
    await shot(page, f"{width}-wa-add")
    await start.click()
    await panel.get_by_text("Устройство привязано", exact=False).wait_for()
    await panel.get_by_role("button", name="Назад", exact=True).click()
    second = panel.locator("details", has_text="Рабочий")
    await second.locator("summary").click()
    await second.get_by_role("button", name="Отключить", exact=True).click()
    await second.get_by_role("button", name="Отмена").click()
    assert calls == ["start"]
    await second.get_by_role("button", name="Отключить", exact=True).click()
    await second.get_by_role("button", name="Подтвердить отключение").scroll_into_view_if_needed()
    assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-wa-revoke")
    await second.get_by_role("button", name="Подтвердить отключение").click()
    await second.get_by_text("Не подключён", exact=True).wait_for()
    assert calls == ["start", "disconnect"] and primary["linked"]
    await add(sqlite_db, event(1, source="whatsapp"), event(2, source="whatsapp", meta={
        "whatsapp_slot": accounts[1]["id"], "whatsapp_label": "Рабочий", "history": True}))
    await page.goto(f"{served}/console/#inbox")
    inbox = view(page, "inbox")
    # The inbox opens on undecided messages; WhatsApp accounts are filtered in the feed.
    await inbox.get_by_role("button", name="Лента", exact=True).click()
    await inbox.get_by_role("button", name="Фильтры", exact=True).click()
    await inbox.get_by_label("Источник входящих", exact=True).select_option("whatsapp")
    account = inbox.get_by_label("Аккаунт WhatsApp", exact=True)
    await inbox.get_by_text("WhatsApp · Основной", exact=True).wait_for()
    await account.select_option(label="Рабочий")
    await inbox.get_by_text("WhatsApp · Основной", exact=True).wait_for(state="detached")
    await inbox.get_by_text("WhatsApp · Рабочий", exact=True).wait_for()
    assert await account.input_value() == accounts[1]["id"]
    assert await inbox.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-wa-filter")
    await account.select_option(value="")
    await inbox.get_by_text("WhatsApp · Основной", exact=True).wait_for()
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_whatsapp_second_account_qr_revoke_and_history(served, chromium, sqlite_db, monkeypatch, width):
    """Коннекторы: аккаунты раздельно. Старый QR гаснет. Отзыв второго не трогает первый,
    история второго видна во Входящих, а его вложения недоступны."""
    import base64

    from dashboard.console import whatsapp
    from test_inbox_dispatch import add, event

    primary = {"id": "primary", "name": "Основной", "revision": "a"*24, "state": "connected", "linked": True}
    second = {"id": "2"*16, "name": "Рабочий", "revision": "b"*24, "state": "connected", "linked": True}
    calls, live, revoked = [], {}, []

    async def receiver(action, **body):
        if action == "status":
            return {"state": "connected", "linked": True, "accounts": [primary, second]}
        calls.append((action, body.get("id")))
        if action == "revoke" or action == "disconnect":
            assert body["id"] == second["id"] and body["revision"] == second["revision"]
            second.update(state="new", linked=False)
            second.pop("revision")
            revoked.append(True)
            return {"state": "new", "linked": False, "check_phone": False}
        if action == "cancel":
            live.pop(body["id"], None)
            return {"state": "new"}
        third = body["id"]
        assert third not in (primary["id"], second["id"])
        if action == "start":
            live[third] = sum(c[0] == "start" for c in calls)
        # A new checkerboard per attempt, so an old QR is recognisable.
        shift = live.get(third, 0) * 7
        pixels = base64.b64encode(bytes((i + shift) % 2 for i in range(21**2))).decode()
        return {"state": "pairing", "remaining": 119, "image": {"size": 21, "pixels": pixels}}

    async def download(ident, account, limit):
        if revoked:
            raise ValueError
        return b"\xff\xd8\xffsynthetic"

    monkeypatch.setenv("WA_SOCKET", "/fixture")
    monkeypatch.setattr(whatsapp, "call", receiver)
    monkeypatch.setattr(whatsapp, "download", download)
    media_id = "wa:" + "a"*64
    photo = event(3, source="whatsapp", account="wa:" + "b"*24, meta={
        "whatsapp_slot": second["id"], "whatsapp_label": "Рабочий", "history": True, "server_media": True,
        "media_meta": {"mime": "image/jpeg", "name": "test.jpg"}})
    photo.source_event_id = media_id
    await add(sqlite_db, event(1, source="whatsapp"), event(2, source="whatsapp", meta={
        "whatsapp_slot": second["id"], "whatsapp_label": "Рабочий", "history": True}), photo)
    page, errors = await open_console(chromium, served, width, "#connectors")
    page.set_default_timeout(8000)
    panel = await open_connector(page, "whatsapp")
    # Connectors list the accounts separately.
    await panel.locator("details", has_text="Основной").wait_for()
    await panel.locator("details", has_text="Рабочий").wait_for()
    assert await panel.locator("details.cn-account").count() == 2
    # Old QR: leaving the form cancels the attempt for that account; a new one is a new code.
    await panel.get_by_role("button", name="Добавить ещё WhatsApp").click()
    await panel.get_by_label("Имя аккаунта").fill("Третий")
    await panel.get_by_role("button", name="Показать QR-код").click()
    await panel.locator("canvas").wait_for()
    shown = await panel.locator("canvas").evaluate("el => el.toDataURL()")
    async with page.expect_response(re.compile("whatsapp/cancel")):
        await panel.get_by_role("button", name="Отменить", exact=True).click()
    assert [c[0] for c in calls] == ["start", "cancel"] and not live
    assert not await panel.locator("canvas").count()
    await panel.get_by_role("button", name="Добавить ещё WhatsApp").click()
    await panel.get_by_label("Имя аккаунта").fill("Третий")
    await panel.get_by_role("button", name="Показать QR-код").click()
    await panel.locator("canvas").wait_for()
    assert await panel.locator("canvas").evaluate("el => el.toDataURL()") != shown
    # Closing the form refreshes the statuses and rebuilds the rows. Wait for that before touching them.
    async with page.expect_response(re.compile(r"api/connectors$")):
        await panel.get_by_role("button", name="Отменить", exact=True).click()
    busy = "[data-view='connectors']"
    await page.locator(f"{busy}[aria-busy], {busy} [aria-busy]").wait_for(state="detached")
    # Revoking only the selected account.
    row = panel.locator("details", has_text="Рабочий")
    await row.locator("summary").click()
    await row.get_by_role("button", name="Отключить", exact=True).click()
    await row.get_by_role("button", name="Подтвердить отключение").click()
    await row.get_by_text("Не подключён", exact=True).wait_for()
    assert ("disconnect", second["id"]) in calls or ("revoke", second["id"]) in calls
    assert primary["linked"] and primary["state"] == "connected"
    assert not await panel.locator("details", has_text="Основной").get_by_text("Не подключён").count()
    # Inbox keeps account selection and the revoked account's history, without its file.
    await page.goto(f"{served}/console/#inbox")
    inbox = view(page, "inbox")
    # The inbox opens on undecided messages; WhatsApp accounts are filtered in the feed.
    await inbox.get_by_role("button", name="Лента", exact=True).click()
    await inbox.get_by_role("button", name="Фильтры", exact=True).click()
    await inbox.get_by_label("Источник входящих", exact=True).select_option("whatsapp")
    account = inbox.get_by_label("Аккаунт WhatsApp", exact=True)
    await inbox.get_by_text("WhatsApp · Основной", exact=True).wait_for()
    await account.select_option(label="Рабочий")
    await inbox.get_by_text("WhatsApp · Основной", exact=True).wait_for(state="detached")
    assert await inbox.get_by_text("WhatsApp · Рабочий", exact=True).count() == 2
    files = []
    page.on("response", lambda r: files.append(r.status) if "/files/0" in r.url else None)
    await inbox.get_by_text("private 3", exact=False).first.click()
    placeholder = view(page, "inbox").get_by_text("Аккаунт отключён, вложения недоступны", exact=False)
    await placeholder.first.wait_for()
    assert not files and not await page.locator('img[src*="/files/"]').count()
    assert await inbox.get_by_text("private 3", exact=False).count()
    gone = await page.request.get(f"{served}/console/api/inbox/3/files/0")
    assert gone.status == 410 and (await gone.json())["detail"] == "Аккаунт отключён, вложения недоступны"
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
    panel = await open_connector(page, "whatsapp")
    begin = panel.get_by_role("button", name="Подключить WhatsApp", exact=True)
    await begin.click()
    await panel.get_by_text("WhatsApp на сервере", exact=True).wait_for()
    assert set(calls) == {"status"}
    await panel.get_by_role("button", name="Показать QR-код").click()
    await panel.locator("canvas").wait_for()
    assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert calls.count("start") == 1
    assert await panel.locator("canvas").evaluate("""el => {
        const rect = el.getBoundingClientRect();
        return [rect.top+1, rect.bottom-1].every(y => document.elementFromPoint(rect.x+10, y) === el);
    }""")
    await shot(page, f"{width}-wa-fixture")
    async with page.expect_response(re.compile("whatsapp/cancel")):
        await panel.get_by_role("button", name="Отменить", exact=True).click()
    await begin.wait_for()
    assert not await panel.locator("canvas").count()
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
async def test_connectors_navigation_and_reauth(served, chromium, sqlite_db, monkeypatch, width):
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
    await go(page, "office", "connectors")
    section = view(page, "connectors")
    row = section.locator(".cn-row[data-key='gmail']")
    await row.get_by_text("Выключен", exact=True).wait_for()
    assert not forms and not writes
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-connectors")
    close = window(page, "office").get_by_role("button", name="Закрыть карточку")
    for key in ("whatsapp", "gmail"):
        gmail = await open_connector(page, key)
        assert await gmail.locator("a").count() == (key == "gmail")
        if key == "whatsapp":
            await shot(page, f"{width}-device")
        if key != "gmail":
            await close.click()
    status = gmail.locator(".cn-status")
    assert not forms and not writes
    async with page.expect_popup() as popup:
        await gmail.get_by_role("link", name="Подключить", exact=True).click()
    await (await popup.value).close()
    assert forms == ["https://dashboard.invalid/sources/gmail/connect"]
    await gmail.get_by_text("Продолжить проверку").click()
    await gmail.get_by_role("status").filter(has_text="Gmail").wait_for()
    await status.get_by_text("Выключен", exact=True).wait_for()
    async with sqlite_db() as db:
        db.add(GmailAccountRow(email="fixture", refresh_token_enc="fixture", needs_reauth=True))
    await go(page, "office", "tasks")
    assert not await view(page, "tasks").locator(".connector-alerts").count()
    await go(page, "office", "connectors")
    await page.get_by_role("button", name="Обновить раздел").click()
    await row.get_by_text("Нужен вход", exact=True).wait_for()
    gmail = await open_connector(page, "gmail")
    await gmail.get_by_text("Нужен повторный вход.", exact=True).wait_for()
    await shot(page, f"{width}-reauth")
    async with page.expect_popup() as popup:
        await gmail.get_by_role("link", name="Переподключить").click()
    await (await popup.value).close()
    async with sqlite_db() as db:
        await db.execute(update(GmailAccountRow).values(needs_reauth=False))
    await gmail.get_by_text("Продолжить проверку").click()
    await status.get_by_text("Подключён", exact=True).wait_for()
    await gmail.get_by_text("Отключить", exact=True).click()
    await gmail.get_by_text("Отмена").click()
    assert not writes
    await gmail.get_by_text("Отключить", exact=True).click()
    await shot(page, f"{width}-disconnect")
    await gmail.get_by_text("Подтвердить отключение").click()
    await status.get_by_text("Выключен", exact=True).wait_for()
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
    ring = page.locator("#dock [data-id='office'] .attn")
    await ring.wait_for()
    assert await ring.inner_text() == "1" and await ring.get_attribute("title") == "1 вопрос"
    assert await page.locator("#bar [data-live-status]").count() == 1
    assert await page.locator("b:text('задача')").count() == 0
    assert not await page.locator("#launcher .desk-metrics").get_by_text("Поток событий", exact=True).count()
    await scroll_to(page, "#launcher .desk-metrics")  # ниже экрана плитки не читаются
    await page.locator("#launcher .desk-metrics").get_by_text("1,00 $", exact=True).wait_for()
    assert await page.locator("#launcher .desk-metric").count() == 5
    inbox_sla = page.locator("#launcher .desk-metric").filter(has_text="Входящие")
    await inbox_sla.get_by_text("≤60 с · 24 ч").wait_for()
    assert "Получение → решение" in await inbox_sla.get_attribute("aria-description")
    dev_sla = page.locator("#launcher .desk-metric").filter(has_text="Разработка")
    await dev_sla.get_by_text("≤60 с · 24 ч").wait_for()
    assert "Готовность → приём" in await dev_sla.get_attribute("aria-description")
    # на карточке вопрос open и вопрос answered: ответить можно только на первый
    assert await summary.get_by_role("button", name="Ответить").count() == 1
    assert await summary.get_by_text("Какой порт?").count() == 0
    await shot(page, f"{width}-home")

    await go(page, "office", "tasks")
    board = view(page, "tasks").locator(".board")
    await board.wait_for()
    assert await board.locator("[data-column]").evaluate_all(
        "cols => cols.map(c => c.dataset.column)") == [
            "new", "work", "check", "release", "waiting", "stuck", "paused", "done",
        ]
    assert await board.locator("[data-column='waiting'] [data-task='T-held']").count() == 1
    assert await board.locator("[data-column='new'] [data-task='T-free']").count() == 1
    assert await board.locator("[data-column='waiting'] .count").inner_text() == "1"
    assert await board.locator("[data-column='done'] .count").inner_text() == "0"
    assert not await board.locator("[data-column='done'] .kcard").count()
    assert await summary.is_visible()  # дашборд — нижний слой, он под окном и не прячется
    await shot(page, f"{width}-tasks")

    await board.locator("[data-task='T-held']").click()
    card = page.locator("[data-card='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    assert await board.is_visible() == (width == 1280)
    assert page.url.endswith("#task:main:T-held")
    assert await card.get_by_role("button", name="Ответить").count() == 1
    await card.get_by_label("Действия с задачей").click()
    await card.get_by_label("Причина (необязательно)").fill("проверка пульта")
    await card.locator("[data-action='pause']").click()
    await card.locator("[data-action='resume']").wait_for()
    await page.keyboard.press("Escape")
    await card.get_by_label("Ответ").fill("my.zapleo.com")
    await card.get_by_role("button", name="Ответить").click()
    await card.locator(".story-text", has_text="my.zapleo.com").first.wait_for(state="attached")
    await shot(page, f"{width}-task")
    await page.locator(".win[data-win='office'] .inspector").get_by_role("button", name="Назад").click()
    await board.locator("[data-task='T-free']").wait_for()
    assert await card.count() == 0
    assert page.url.endswith("#tasks")

    directory = await open_directory(page, "s-1")
    await directory.locator('.ag-found[data-key*="s-1"]').wait_for()
    await shot(page, f"{width}-executors")

    await page.goto(f"{served}/console/#sla")
    await view(page, "sla").get_by_role("heading", name="Все задачи Офиса по дням").wait_for()

    await go(page, "office", "connectors")
    await view(page, "connectors").get_by_text("Служебное", exact=True).click()
    sites = await open_connector(page, "sites")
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
    await page.wait_for_url("**/#connectors")
    await connect.wait_for()

    for section in OFFICE_SECTIONS:
        assert await window(page, "office").locator(f".sections-menu option[value='{section}']").count() == 1
    assert not await window(page, "office").locator(".sections-menu option[value='settings']").count()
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
            await content.locator("h1:visible").first.wait_for()
            assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), section
        await shot(page, f"{width}-{app}")
    await go(page, "broker", "pool")
    await page.get_by_text("23 из 24 работают", exact=True).wait_for()
    directory = await open_directory(page, "Атлас")
    await directory.locator(".ag-found").click()
    await window(page, "team").locator(".am-panel").get_by_role("button", name="Права и связи").wait_for()

    create = page.locator("#bar").get_by_role("button", name="Создать")
    if await create.is_visible():
        await go(page, "office", "tasks")
        await create.click()
        await page.locator("#popover").get_by_role("button", name="Новая задача").click()
        form = page.locator("dialog.sheet")
        await form.get_by_placeholder("Что нужно сделать?").fill("Офис")
        await form.locator("textarea").fill("Тестовый результат")
        await form.locator("button[type='submit']").click()
        await page.locator("[data-card='task:main:T-free']").get_by_text("Свободная <b>задача</b>").first.wait_for()

    theme = page.get_by_role("button", name="Тёмная тема")
    assert await theme.get_attribute("aria-pressed") == "true"
    await theme.click()
    assert await page.locator("body.dark").count() == 0
    assert await theme.get_attribute("aria-pressed") == "false"
    assert await no_sideways_scroll(page)
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_kanban_all_tasks_with_one_search_field(served, chromium, width):
    await tasks.claim(room="main", task_id="T-work", agent="codex", lease_seconds=60,
                      title="Рабочая задача", paths=["D:/Projects/SintOS/api"])
    await tasks.release(room="main", task_id="T-work", agent="codex", fencing_token=1,
                        status="open")
    page, problems = await open_console(chromium, served, width)
    await go(page, "office", "tasks")
    board = view(page, "tasks").locator(".board")
    await board.locator("[data-task='T-work']").wait_for()
    await board.locator("[data-task='T-held']").wait_for()
    assert not await view(page, "tasks").get_by_role("group", name="Область").count()
    bar = view(page, "tasks").locator(".kbar")
    assert await bar.locator(":scope > *").count() == 1
    await bar.get_by_role("searchbox", name="Поиск задач").wait_for()
    assert not await window(page, "office").locator("[data-tab='sla']:visible").count()
    await page.reload()
    await board.locator("[data-task='T-work']").wait_for()
    await board.locator("[data-task='T-work']").click()
    await page.locator("[data-card='task:main:T-work']").get_by_text("Рабочая задача").first.wait_for()
    assert await no_sideways_scroll(page)
    assert problems == []


async def test_board_live_titles_age_and_reorder_keep_the_right_action(served, chromium):
    page, problems = await open_console(chromium, served, 375)
    result = await page.evaluate("""async () => {
      const {kanbanBoard} = await import("./static/js/views/kanban.js");
      const selected = [];
      const open = (_, p) => selected.push(p.taskId);
      const kanban = kanbanBoard({open});
      const root = document.createElement("div");
      const items = Array.from({length:200}, (_, i) => ({
        task_id:String(i), room:"main", title:"Задача " + i, area:"personal",
        state:"in_progress", age_s:30, responsible:"Acer", progress_text:"Начали проверку"
      }));
      items.forEach((item, i) => { item.created_at = new Date(1700000000000 + i).toISOString(); });
      root.append(kanban.root);
      kanban.update({work:items});
      const first = root.querySelector(".kcard");
      const refresh = () => kanban.update({work:items});
      items.forEach(item => { item.title += " готова"; item.progress_text = "Проверили версию"; });
      refresh();
      first.click();
      const count = [...root.querySelectorAll(".kcard")].filter(el =>
        el.querySelector(".title").textContent.endsWith(" готова") &&
        el.querySelector(".klast").textContent === "Проверили версию").length;
      items.reverse();
      items[0].responsible = "Cloud";
      items[0].created_at = new Date(1699999999000).toISOString();
      refresh();
      const top = root.querySelector(".kcard");
      top.click();
      return [count, root.querySelectorAll(".kcard")[1] === first,
        top.textContent.includes("Cloud"), selected];
    }""")
    assert result == [200, True, True, ["0", "199"]]
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_desktop_has_no_task_board_and_ignores_the_saved_area(served, chromium, width):
    """Доска задач живёт в разделе «Задачи». Сохранённая раньше область стол не прячет."""
    page, problems = await open_console(chromium, served, width)
    asked = []
    page.on("request", lambda request: asked.append(request.url))
    await page.evaluate("""localStorage.setItem("console.kanban", JSON.stringify({area: "work"}))""")
    await page.reload()
    summary = view(page, "summary")
    await summary.get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    assert not await page.locator("#launcher").get_by_text("Все задачи").count()
    assert not await page.locator("#launcher").get_by_role("group", name="Область").count()
    assert not [url for url in asked if url.endswith("/api/stuck")]
    # The dashboard can refresh between Playwright calls. Compare positions in a single layout.
    assert not await page.locator("#launcher .inbox-feed, #launcher .now, #launcher .vo-arrivals").count()
    assert not [url for url in asked if "/api/inbox/feed" in url or url.endswith(("/api/activity", "/views/inbox-feed.js"))]
    widgets = [".desk-actions", ".vo-office", ".desk-metrics", ".desk-sla", ".desk-gantt"]
    for selector in widgets:
        await page.locator(f"#launcher {selector}").wait_for(state="visible")
    asks, office, metrics, sla, gantt = await page.locator("#launcher").evaluate(
        """(root, selectors) => selectors.map(s => root.querySelector(s).getBoundingClientRect().toJSON())""",
        widgets,
    )
    assert all(box["width"] > 0 and box["height"] > 0 for box in (asks, office, metrics, sla, gantt))
    # Вопрос владельцу стоит выше всего остального на столе.
    assert asks["y"] + asks["height"] <= office["y"]
    assert office["y"] + office["height"] <= metrics["y"]
    assert 0 <= gantt["y"] - max(box["y"] + box["height"] for box in (metrics, sla)) <= 20
    assert await no_sideways_scroll(page)
    await shot(page, f"desktop-{width}")
    await go(page, "office", "tasks")
    await view(page, "tasks").locator("[data-task='T-held']").wait_for()
    assert problems == []


async def test_board_done_has_no_daily_filter(served, chromium, sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        for n, hours in enumerate([48, 1, 72]):
            db.add(RoomTaskRow(room="main", task_id=f"done-ui-{n}", title=f"Готово {n}", created_by="dot",
                               status="done", created_at=now - timedelta(hours=hours + 3),
                               updated_at=now - timedelta(hours=hours)))
    page, problems = await open_console(chromium, served, 1280, "#tasks")
    done = view(page, "tasks").locator("[data-column='done']")
    await done.get_by_role("heading", name=re.compile(r"Готово\s*3")).wait_for()
    assert not await done.locator("[data-task]").count()
    await done.get_by_role("button", name="Загрузить", exact=True).click()
    await done.locator("[data-task='done-ui-0']").wait_for()
    assert "Готово" in await done.get_by_role("heading").inner_text()
    assert await done.locator(".count").inner_text() == "3"
    assert await done.locator("[data-task]").evaluate_all("xs=>xs.map(x=>x.dataset.task)") == [
        "done-ui-2", "done-ui-0", "done-ui-1",
    ]
    assert not problems


async def test_summary_groups_questions_by_author(served, chromium):
    for task_id, agent in (("T-codex-1", "codex"), ("T-claude-2", "claude"), ("T-codex-2", "codex")):
        token = (await tasks.claim(room="main", task_id=task_id, agent=agent, lease_seconds=900,
                                   title=task_id))["fencing_token"]
        await questions.ask(room="main", task_id=task_id, agent=agent, fencing_token=token,
                            question=f"Вопрос {task_id}")
    await for_the_owner()
    page, problems = await open_console(chromium, served, 1280)
    summary = view(page, "summary")
    await summary.get_by_role("heading", name="Тебя ждут 4 вопроса").wait_for()
    rows = await summary.locator(".asks > li").evaluate_all(
        "xs => xs.map(x => [x.className, x.querySelector('h3, label').textContent.trim()])")
    groups: dict[str, int] = {}
    for kind, text in rows:
        if kind == "ask-author":
            assert text not in groups  # один автор — одна группа
            groups[text] = 0
        else:
            author = list(groups)[-1]
            assert text.startswith(f"{author} · ")
            groups[author] += 1
    assert groups == {"Claude": 2, "Codex": 2}
    assert problems == []


async def test_answer_in_the_summary_clears_the_question(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    summary = view(page, "summary")
    await summary.get_by_label("Ответ").fill("my.zapleo.com")
    await summary.get_by_role("button", name="Ответить").click()
    await summary.locator(".desk-actions").wait_for(state="detached")
    assert await page.locator("#launcher .vo-office").is_visible()
    assert problems == []


async def test_desktop_window_minimizes_maximizes_moves_and_remembers(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await go(page, "office", "tasks")
    office = window(page, "office")
    dock = page.locator("#dock [data-id='office']")
    assert await dock.get_attribute("aria-pressed") == "true"

    # другое приложение открывается поверх: окон несколько, Офис остаётся под ним
    await page.locator("#dock [data-id='vera']").click()
    await window(page, "vera").locator(".content h1").first.wait_for()
    assert await office.is_visible()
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
    stage = await page.locator("#stage").bounding_box()
    rail = await page.locator("#dock").bounding_box()
    assert restored < stage["width"] <= 1280
    assert stage["y"] + stage["height"] <= rail["y"]
    assert rail["width"] > rail["height"]
    await office.get_by_role("button", name="Развернуть").click()
    assert (await office.bounding_box())["width"] == pytest.approx(stage["width"], abs=1)
    await office.locator(".titlebar strong").dblclick()
    assert (await office.bounding_box())["width"] == pytest.approx(restored, abs=1)

    before = await office.bounding_box()
    bar = await office.locator(".titlebar strong").bounding_box()
    await page.mouse.move(bar["x"] + 20, bar["y"] + 5)
    await page.mouse.down()
    await page.mouse.move(bar["x"] - 30, bar["y"] + 25)
    async with page.expect_response(lambda r: r.request.method == "PUT" and "api/prefs/windows" in r.url):
        await page.mouse.up()
    moved = await office.bounding_box()
    assert moved["x"] < before["x"]
    title = office.locator(".titlebar strong")
    await title.press("ArrowRight")
    async with page.expect_response(lambda r: r.request.method == "PUT" and "api/prefs/windows" in r.url):
        await office.locator(".grip").press("ArrowLeft")
    adjusted = await office.bounding_box()
    assert adjusted["x"] > moved["x"]
    assert adjusted["width"] == pytest.approx(moved["width"] - 20, abs=1)
    await page.reload()
    await view(page, "tasks").locator(".board").wait_for()
    assert abs((await office.bounding_box())["x"] - adjusted["x"]) < 2

    await open_connectors(page)
    assert page.url.endswith("#connectors")
    await shot(page, "1280-desktop")

    await sign_out(page)
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


@pytest.mark.parametrize("served", ["late-connectors"], indirect=True)
async def test_sign_out_after_slow_connectors_leaves_no_errors(served, chromium):
    # Выход до ответов «Коннекторов» здесь даёт 401 в каждом прогоне, а не изредка.
    page, problems = await open_console(chromium, served, 1280, "#tasks")
    await view(page, "tasks").locator(".board").wait_for()
    await open_connectors(page)
    await sign_out(page)
    await page.get_by_text("Войти через Telegram").wait_for()
    assert problems == []


async def test_hash_opens_the_matching_app_section_or_task(served, chromium):
    page, problems = await open_console(chromium, served, 1280, "#task:main:T-held")
    card = page.locator("[data-card='task:main:T-held']")
    await card.get_by_text("Какой домен?").first.wait_for()
    assert await window(page, "office").is_visible()
    await page.evaluate("location.hash = 'hub'")
    await view(page, "connectors").get_by_role("heading", name="Инструменты агентов").wait_for()
    assert await window(page, "office").is_visible()

    phone, phone_problems = await open_console(chromium, served, 375, "#settings")
    await window(phone, "office").wait_for()  # убранный «Журнал правил»: старая закладка ведёт в «Офис»
    assert not await view(phone, "events").count() and not await view(phone, "settings").count()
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
    window_rect = await office.bounding_box()
    rail = await page.locator("#dock").bounding_box()
    assert window_rect["width"] >= 360
    assert window_rect["y"] + window_rect["height"] <= rail["y"]
    assert rail["width"] > rail["height"]
    side = office.locator("aside")
    # разделы — строкой над экраном, прокручиваются вбок; сама страница вбок не едет
    assert (await side.bounding_box())["height"] < 70
    assert await side.evaluate("e => e.scrollWidth > e.clientWidth")
    for app in ["office", "team", "broker", "finance", "vera"]:
        assert await page.locator(f"#dock [data-id='{app}']").is_visible()
    await side.locator("[data-section='connectors']").click()
    await view(page, "connectors").get_by_text("Служебное", exact=True).click()
    await (await open_connector(page, "sites")).locator("form[data-cloudflare='connect']").wait_for()
    assert await no_sideways_scroll(page)
    await shot(page, "375-phone")
    assert problems == []


async def test_sign_out_closes_the_stream_here_and_in_other_tabs(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    other = await page.context.new_page()
    other_problems = errors_of(other)
    await other.goto(f"{served}/console/")
    for tab in (page, other):
        await tab.locator('html[data-live="online"]').wait_for(state="attached")
        await view(tab, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
        await tab.wait_for_load_state("networkidle")  # поздние чтения стола получили бы 401
    await sign_out(page)
    # другая вкладка узнаёт о выходе сама, без действий пользователя
    for tab in (page, other):
        await tab.get_by_text("Войти через Telegram").wait_for()
    assert problems == other_problems == []


@pytest.mark.parametrize("dark", [True, False], ids=["dark", "light"])
@pytest.mark.parametrize("width", [375, 1280])
async def test_sign_out_everywhere_asks_first_and_closes_other_browsers(served, chromium, width, dark):
    page, problems = await open_console(chromium, served, width)
    await page.evaluate("dark => localStorage.setItem('vera-os.dark', dark)", str(dark).lower())
    await page.reload()
    elsewhere, _ = await open_console(chromium, served, 1280)
    for tab in (page, elsewhere):
        await tab.locator('html[data-live="online"]').wait_for(state="attached")
        await tab.wait_for_load_state("networkidle")

    async def ask():
        await page.locator("#bar .brand").click()
        await page.locator("#popover").get_by_role("button", name="Выйти везде").scroll_into_view_if_needed()
        await shot(page, f"menu-{'dark' if dark else 'light'}-{width}")
        await page.locator("#popover").get_by_role("button", name="Выйти везде").click()
        return page.get_by_role("dialog", name="Выйти везде?")

    dialog = await ask()
    assert "на всех устройствах" in await dialog.inner_text() and await no_sideways_scroll(page)
    await shot(page, f"confirm-{'dark' if dark else 'light'}-{width}")
    await dialog.get_by_role("button", name="Отмена").click()
    await dialog.wait_for(state="detached")
    assert (await page.request.get(f"{served}/console/api/prefs")).status == 200

    await (await ask()).get_by_role("button", name="Выйти везде").click()
    await page.get_by_text("Войти через Telegram").wait_for()
    assert (await elsewhere.request.get(f"{served}/console/api/prefs")).status == 401
    # поток в другом браузере закрывается сам, вкладка уходит на страницу входа
    await elsewhere.get_by_text("Войти через Telegram").wait_for(timeout=30000)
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
        style = await page.evaluate("""() => {
            const body = getComputedStyle(document.body);
            const panel = getComputedStyle(document.querySelector('.signin main'));
            return { theme: body.colorScheme, backdrop: body.backgroundImage, panel: panel.backgroundColor,
                     surface: body.getPropertyValue('--surface').trim() };
        }""")
        assert style["theme"] == "dark" and "radial-gradient" in style["backdrop"]
        assert "url(" not in style["backdrop"] and style["surface"]
        assert style["panel"] != "rgba(0, 0, 0, 0)"
    assert failed == []


async def test_sign_in_code_from_the_fragment_opens_the_console_once(served, chromium):
    code = session.issue_code(session.state_of("nonce-1"), "0" * 64, 1)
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
        data = await (await route.fetch()).json()
        for item in data["items"]:
            if (item["room"], item["task_id"]) == ("main", "T-held"):
                item["title"] = "Новое название"
        await route.fulfill(json=data)

    await page.route("**/api/desktop/questions", renamed_task)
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
    await summary.locator(".desk-actions").wait_for(state="detached", timeout=15000)
    assert await page.evaluate("window.__marker") == 1
    assert problems == []


async def open_atlas_editor(page):
    directory = await open_directory(page, "Атлас")
    await directory.locator(".ag-found").click()
    team = window(page, "team")
    await team.locator(".am-panel").get_by_role("button", name="Изменить агента").click()
    return page.get_by_role("dialog", name="Настройки агента", exact=True)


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
    await panel.wait_for(state="hidden")
    assert saved and saved[0]["active"] is True


async def test_agent_form_offers_only_models_the_account_lists_and_keeps_the_saved_one(served, chromium):
    page, _ = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    row = {"owned_by": "codex-sub", "capabilities": ["chat:fast"], "eligible": True}
    models = [{**row, "id": ATLAS["model"], "offered": False}, {**row, "id": "codex-sub/fixture-gone", "offered": False},
              {**row, "id": "codex-sub/fixture-new", "offered": True}, {**row, "id": "codex-sub/fixture-unknown"}]
    await page.route(re.compile(r"/api/studio/models"), lambda route: route.fulfill(json=models))
    panel = await open_atlas_editor(page)
    picker = panel.get_by_label("Модель Брокера")
    await picker.locator("option", has_text="fixture-new").wait_for(state="attached")
    assert await picker.input_value() == ATLAS["model"]
    assert await picker.locator("option").all_inner_texts() == [
        ATLAS["model"] + " · аккаунт сейчас не предлагает", "codex-sub/fixture-new", "codex-sub/fixture-unknown",
        "Ввести ID модели для черновика"]
    assert await panel.get_by_label("Активировать агента").is_checked()
    await panel.get_by_text("Модель доступна по подписке").wait_for()


async def agent_reload_does_not_replace_studio_view(page, destination):
    data = {**STUDIO["team"], "agents": [ATLAS, {**ATLAS, "agent_def_id": "iris", "name": "Ирис"}],
            "templates": {"agents": ["atlas"], "plans": []}}
    await page.route("**/api/studio/team", lambda route: route.fulfill(json=data))
    await open_legacy_team(page, "policy")
    team = window(page, "team")
    old_view = team.locator('[data-view="agents-live"]')
    templates = old_view.locator('[data-key="studio-templates"]')
    await templates.get_by_text("Стартовые шаблоны Studio", exact=True).click()
    await templates.get_by_role("button", name="Атлас", exact=True).click()
    profile = team.locator(".inspector[open]")
    await profile.locator(".body").evaluate("body => body.dataset.beforeAgentReload = ''")
    edit = profile.get_by_role("button", name="Изменить агента")
    await edit.click()
    editor = page.get_by_role("dialog", name="Настройки агента", exact=True)
    await playwright.expect(editor.get_by_label("Модель Брокера")).to_have_value(ATLAS["model"])

    reading, resume = asyncio.Event(), asyncio.Event()

    async def hold_reload(route):
        reading.set()
        await resume.wait()
        await route.fulfill(json=data)

    await page.route("**/api/studio/team", hold_reload)
    await page.route("**/api/studio/agents/atlas", lambda route: route.fulfill(json={**ATLAS, "version": 2}))
    await old_view.evaluate("view => view.dataset.beforeReload = ''")
    try:
        await editor.get_by_role("button", name="Сохранить версию").click()
        await asyncio.wait_for(reading.wait(), timeout=5)
        await editor.wait_for(state="hidden")
        await playwright.expect(page.locator("#toast")).to_contain_text("Сохранена версия 2")
        if destination == "section":
            await go(page, "team", "schedule")
            await page.wait_for_url("**/#schedule")
        else:
            await edit.click()
            await editor.get_by_label("Имя", exact=True).fill("Черновик новой версии")
    finally:
        resume.set()
    await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    if destination == "section":
        await playwright.expect(profile).to_have_count(0)
    else:
        await playwright.expect(editor.get_by_label("Имя", exact=True)).to_have_value("Черновик новой версии")
        await playwright.expect(team.locator("[data-before-agent-reload]")).to_be_attached()
        await editor.get_by_role("button", name="Отмена", exact=True).click()
        await playwright.expect(edit).to_be_visible()


@pytest.mark.parametrize("destination", ["office", "section", "editor"])
async def test_late_agent_save_does_not_close_the_new_task_draft(served, chromium, destination):
    page, problems = await open_console(chromium, served, 1280)
    await view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    if destination != "office":
        await agent_reload_does_not_replace_studio_view(page, destination)
        assert problems == []
        return

    async def slow_save(route):
        await asyncio.sleep(1.5)
        await route.fulfill(status=200, content_type="application/json", body=json.dumps({**ATLAS, "version": 2}))

    await page.route(re.compile(r"/api/studio/agents/atlas$"), slow_save)
    panel = await open_atlas_editor(page)
    async with page.expect_response(re.compile(r"/api/studio/agents/atlas$")):
        await panel.locator("button[type='submit']").click()
        # Пока сохранение агента в пути, переход по ссылке закрывает форму.
        await page.evaluate("location.hash = 'tasks'")
        await panel.wait_for(state="hidden")
        await page.locator("#bar").get_by_role("button", name="Создать").click()
        await page.locator("#popover").get_by_role("button", name="Новая задача").click()
        draft = page.locator("dialog.sheet")
        await draft.get_by_placeholder("Что нужно сделать?").fill("Черновик")
    assert await draft.get_by_placeholder("Что нужно сделать?").input_value() == "Черновик"
    assert await page.locator("#toast").is_hidden()
    assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_architect_preset_uses_common_schedule_editor(served, chromium, width):
    page, problems = await open_console(chromium, served, width, "#flows")
    await page.get_by_role("button", name="Настроить архитектурный обзор").click()
    form = page.get_by_role("dialog", name="Новый процесс", exact=True)
    await playwright.expect(form.get_by_label("Название", exact=True)).to_be_focused()
    await playwright.expect(form.get_by_role("button", name="Развернуть карточку")).to_have_count(0)
    assert await form.get_by_label("Интервал в минутах").input_value() == "360"
    await form.get_by_role("combobox").filter(has=page.locator('option[value="atlas"]')).select_option("atlas")
    await form.get_by_placeholder("ID моделей через запятую").fill("codex-sub/test, claude-sub/test")
    await form.get_by_label("Включить автозапуск").check()
    async with page.expect_request("**/studio/plans/architect-review") as submission:
        await form.get_by_role("button", name="Сохранить процесс").click()
    body = (await submission.value).post_data_json
    assert body["trigger"] == "interval" and body["interval_minutes"] == 360 and body["enabled"]
    assert body["steps"][0]["models"] == ["codex-sub/test", "claude-sub/test"]
    assert body["steps"][0]["read_only"]
    assert "IT STEP" in body["steps"][0]["prompt"]
    await form.wait_for(state="hidden")

    await page.get_by_role("button", name="Изменить", exact=True).click()
    editor = page.get_by_role("dialog", name="Настройка процесса", exact=True)
    title = editor.get_by_label("Название", exact=True)
    await playwright.expect(title).to_be_focused()
    await playwright.expect(title).to_have_value("Утренняя планёрка")
    await title.fill("Утренний обзор")
    archive = editor.get_by_role("button", name="В архив", exact=True)
    save = editor.get_by_role("button", name="Сохранить процесс")
    confirm = page.get_by_role("dialog", name="Архивировать?", exact=True)
    path = "**/studio/plans/morning"
    saving, resume = asyncio.Event(), asyncio.Event()

    async def reject_edit(route):
        saving.set()
        await resume.wait()
        await route.fulfill(status=409, json={"detail": "Процесс изменился"})

    await page.route(path, reject_edit, times=1)
    await save.click()
    try:
        await asyncio.wait_for(saving.wait(), timeout=5)
        await playwright.expect(archive).to_be_disabled()
        await archive.evaluate("button => button.click()")
        await playwright.expect(confirm).to_be_hidden()
    finally:
        resume.set()
    await playwright.expect(editor.get_by_text("Процесс изменился", exact=True)).to_be_visible()
    await playwright.expect(archive).to_be_enabled()
    await archive.click()
    await confirm.get_by_role("button", name="Отмена", exact=True).click()
    await playwright.expect(confirm).to_be_hidden()
    await playwright.expect(title).to_have_value("Утренний обзор")
    async with page.expect_response(path) as update:
        await save.click()
    response = await update.value
    assert response.ok and response.request.method == "POST"
    body = response.request.post_data_json
    assert body["title"] == "Утренний обзор" and body["rev"] == 1
    assert body["steps"][0]["prompt"] == "Сводка"
    await playwright.expect(editor).to_be_hidden()
    await playwright.expect(page).to_have_url(re.compile("#flows$"))
    assert not [problem for problem in problems if not problem.endswith("409 (Conflict)")]


@pytest.mark.parametrize("existing", [False, True], ids=["new", "edit"])
async def test_late_process_save_stays_in_the_selected_section(served, chromium, existing):
    page, problems = await open_console(chromium, served, 1280, "#flows")
    await page.get_by_role("button", name="Изменить" if existing else "Новый процесс", exact=True).click()
    form = page.get_by_role("dialog", name="Настройка процесса" if existing else "Новый процесс", exact=True)
    title = form.get_by_label("Название", exact=True)
    await playwright.expect(title).to_be_focused()
    await title.fill("Разовый обзор")
    await form.get_by_role("combobox").filter(has=page.locator('option[value="atlas"]')).select_option("atlas")
    await form.get_by_placeholder("Что сотрудник должен сделать и вернуть?").fill("Собери выжимку")

    saving, resume = asyncio.Event(), asyncio.Event()
    path = re.compile(r"/studio/plans/morning$" if existing else r"/studio/plans/[0-9a-f-]+$")

    async def delayed_save(route):
        saving.set()
        await resume.wait()
        await studio_api(route)

    await page.route(path, delayed_save)
    async with page.expect_response(path) as pending:
        await form.get_by_role("button", name="Сохранить процесс").click()
        try:
            await asyncio.wait_for(saving.wait(), timeout=5)
            await page.evaluate("location.hash = 'approvals'")
            await form.wait_for(state="hidden")
            await view(page, "inbox").wait_for()
        finally:
            resume.set()
    response = await pending.value
    assert response.ok
    body = response.request.post_data_json
    assert body["title"] == "Разовый обзор" and body["rev"] == int(existing)
    assert body["steps"][0]["review"] is False
    assert body["trigger"] == "manual" and not body["enabled"]
    await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    await playwright.expect(page).to_have_url(re.compile("#inbox$"))
    await playwright.expect(page.locator("#toast")).to_be_hidden()
    assert not problems


@pytest.mark.parametrize("case", ["no-version", "old-version", "missing", "inactive", "changed-policy"])
async def test_flow_editor_uses_current_rights_and_employee(served, chromium, monkeypatch, case):
    team = json.loads(json.dumps(STUDIO["team"]))
    team["scheduler_enabled"] = True
    plan = team["plans"][0]
    plan.update(trigger="daily", enabled=True)
    step = plan["steps"][0]
    agent = team["agents"][0]
    if case == "no-version":
        del step["version"]
    elif case == "old-version":
        agent["version"] += 1
    elif case == "missing":
        step["agent"] = "former-employee"
    elif case == "inactive":
        agent["active"] = False
    else:
        agent["policy"]["rev"] += 1
    monkeypatch.setitem(STUDIO, "team", team)
    valid = case in {"no-version", "old-version", "changed-policy"}
    page, problems = await open_console(chromium, served, 1280, "#flows")
    content = window(page, "team").locator(".content")
    status = "По расписанию" if valid else "Проверьте настройки"
    await playwright.expect(content.get_by_text(status, exact=True)).to_be_visible()
    await playwright.expect(content.get_by_role("button", name="Запустить", exact=True)).to_have_count(int(valid))
    await content.get_by_role("button", name="Изменить", exact=True).click()
    form = page.get_by_role("dialog", name="Настройка процесса", exact=True)
    await playwright.expect(form.get_by_label("Включить автозапуск")).to_be_checked(checked=valid)
    if valid:
        async with page.expect_request("**/studio/plans/morning") as saved:
            await form.get_by_role("button", name="Сохранить процесс").click()
        body = (await saved.value).post_data_json
        assert body["enabled"] is True
        assert "version" not in body["steps"][0]
    assert not problems


@pytest.mark.parametrize("planner,has_run", [(None, True), (True, True), (True, False)])
async def test_schedule_tells_when_the_server_planner_is_off(served, chromium, planner, has_run):
    team = json.loads(json.dumps(STUDIO["team"]))
    plan = team["plans"][0]
    plan.update(trigger="daily", enabled=True, next="2026-12-14T02:00:00Z", last_skip="2026-12-13T02:00:00Z")
    ran_at = "2026-12-13T03:00:00Z" if planner else "2026-12-13T01:00:00Z"
    team["runs"] = [{"id": "schedule-fixture", "plan": plan["id"], "revision": plan["rev"], "title": plan["title"],
                     "trigger": "schedule", "state": "done", "at": ran_at, "index": 0, "steps": plan["steps"],
                     "events": [{"state": "running", "at": ran_at}]}]
    if not has_run:
        # The bounded run history can contain only other plans, even after this plan ran.
        another = team["runs"][0]
        team["runs"] = [{**another, "id": f"other-{i}", "plan": "other-plan"} for i in range(80)]
    team["schedules"] = [{"id": "individual", "title": "Проверка расписания Дуэта",
                          "agent": team["agents"][0]["agent_def_id"], "time": "09:00", "enabled": False,
                          "audience": "claude-duet", "last_run": {"started_at": "2026-12-14T02:00:00Z", "state": "done"}}]
    team["duty_rules"] = [{"id": "shared-rule", "title": "Общее правило проверки",
                           "agent": team["agents"][0]["agent_def_id"], "enabled": True, "audience": "shared"}]
    if planner is not None:
        team["scheduler_enabled"] = planner
    page, problems = await open_console(chromium, served, 1280)
    await page.route(re.compile(r"/api/studio/team"), lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(team)))
    await go(page, "team", "schedule")
    content = window(page, "team").locator(".content")
    await content.get_by_role("heading", name="Расписания и правила").wait_for()
    duet = content.get_by_role("region", name="Дуэт")
    await content.get_by_role("region", name="Общие").get_by_text("Общее правило проверки").wait_for()
    await duet.get_by_text("Проверка расписания Дуэта").wait_for()
    await duet.get_by_text("На паузе", exact=True).wait_for()
    await duet.get_by_text(re.compile(r"Последний запуск.*Готово")).wait_for()
    studio = content.get_by_role("region", name="Процессы Studio")
    if has_run:
        await studio.get_by_text(re.compile(r"Последний запуск.*Готово")).wait_for()
    else:
        await studio.get_by_text("Нет данных о запуске", exact=True).wait_for()
    await studio.get_by_text("Последний пропуск ·", exact=False).wait_for()
    for misleading in ("Ожидание предыдущего запуска", "Последний запуск пропущен", "Запусков ещё не было"):
        assert await studio.get_by_text(misleading, exact=False).count() == 0
    off = content.get_by_text("Плановые запуски на этом сервере выключены")
    if planner:
        await content.get_by_text("Следующий запуск ·").wait_for()
        assert await off.count() == 0
    else:
        await off.wait_for()
        assert await content.get_by_text("Следующий запуск ·").count() == 0
        await content.get_by_role("button", name="Настроить", exact=True).click()
        await page.get_by_role("dialog", name="Настройка процесса", exact=True).get_by_text(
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
    editor = page.get_by_role("dialog", name="Новый агент", exact=True)
    await editor.get_by_placeholder("Например, Ирис").wait_for()
    assert page.url.endswith("#agents-live")
    await page.keyboard.press("Escape")
    await editor.wait_for(state="hidden")
    await page.locator("#dock [data-id='broker']").click()
    await window(page, "broker").locator(".content h1").first.wait_for()
    assert page.url.endswith("#usage")
    await page.locator("#dock [data-id='team']").click()
    assert page.url.endswith("#agents-live")
    # в Офисе карточка всё ещё открыта — адрес снова её
    await page.locator("#dock [data-id='office']").click()
    assert page.url.endswith("#task:main:T-held")
    assert problems == []


async def test_back_to_previous_task_restores_address_and_live_updates(served, chromium):
    page, problems = await open_console(chromium, served, 1280, "#task:main:T-held")
    try:
        first = page.locator("[data-card='task:main:T-held']")
        draft = first.get_by_label("Ответ", exact=True)
        await draft.fill("Черновик первого вопроса")
        await page.evaluate("location.hash = '#task:main:T-free'")
        await page.locator("[data-card='task:main:T-free']").get_by_role("heading", level=1).wait_for()
        await window(page, "office").locator(".inspector").get_by_role("button", name="Назад", exact=True).click()
        await page.wait_for_url("**/#task:main:T-held")
        assert await draft.input_value() == "Черновик первого вопроса"
        await page.locator("html[data-live=online]").wait_for(state="attached")
        async with page.expect_response("**/api/tasks/main/T-held"):
            await tasks.update(room="main", task_id="T-held", agent="claude", fencing_token=1,
                               next_action="Свежий следующий шаг")
        await first.get_by_text("Свежий следующий шаг", exact=True).first.wait_for()
        assert await draft.input_value() == "Черновик первого вопроса"
        assert problems == []
    finally:
        await page.context.close()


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
        await route.fulfill(json={"items": items, "done_day": {"all": 0}, "completed_count": 0})

    await context.route("**/api/queue/board", queue)
    page = await context.new_page()
    await page.goto(f"{served}/console/#tasks")
    board = view(page, "tasks").locator(".board")
    await board.locator("[data-task='T-0']").wait_for()
    assert not await view(page, "tasks").locator(".kjump").count()
    counts = await board.locator("[data-column] .count").evaluate_all(
        "nodes => Object.fromEntries(nodes.map(n => [n.closest('[data-column]').dataset.column, n.textContent]))")
    assert counts == {"new": "8", "work": "1", "check": "0", "release": "0", "waiting": "0",
                      "stuck": "9", "paused": "0", "done": "0"}
    assert await board.locator("[data-task='T-0']").evaluate("e=>e.getBoundingClientRect().width > 300")
    await shot(page, "390-queue")
    work = board.locator("[data-column='work']")
    await playwright.expect(work.locator(".kwho")).to_have_text(["Codex"])
    blocked = board.locator("[data-column='stuck']")
    assert await blocked.get_by_text("заблокирована", exact=True).count() == 9
    assert await no_sideways_scroll(page)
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
    directory = await open_directory(page, "dot")
    assert page.url.endswith("#agents-live")
    rows = directory.locator(".ag-found")
    panel = window(page, "team").locator(".am-panel")
    await rows.first.wait_for()
    assert await rows.count() == 4

    def person(session: str):  # имена совпадают, поэтому строку находит технический адрес
        return directory.locator(f'.ag-found[data-key*="{session}"]')

    await person("Fixture_Local").click()
    work = panel.get_by_role("button", name=re.compile("^Общая задача"))
    assert await work.inner_text() == "Общая задача · В работе"
    assert "Устройство или облако" in await panel.inner_text()
    await panel.get_by_role("button", name="К списку", exact=True).click()
    await person("Dot").click()
    assert "Задача Dot · Назначена" in await panel.inner_text()
    assert "без сессии" not in await panel.inner_text()
    await shot(page, "375-explicit-dot")
    await panel.get_by_role("button", name="К списку", exact=True).click()
    await rows.filter(has_text="без сессии").click()
    assert "Общая задача" not in await panel.inner_text()
    await panel.get_by_text("Открытых задач нет").wait_for()
    await panel.get_by_role("button", name="К списку", exact=True).click()
    await person("Fixture_Remote").click()
    assert await work.inner_text() == "Общая задача · Отвечает"
    assert await no_sideways_scroll(page)
    await shot(page, "375-sessions")
    await work.click()
    detail = page.locator("[data-card='task:main:session-live']")
    people = detail.locator(".task-people > div").filter(has=page.locator(".executor-pill"))
    await playwright.expect(people).to_have_count(1)
    await playwright.expect(people).to_contain_text("ИсполнительCodex")
    await playwright.expect(detail.locator("[data-key=service]")).not_to_contain_text("Отвечает")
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
    content = window(page, "team").locator(".content")
    directory = await open_directory(page)
    await directory.locator(".ag-found").first.wait_for(timeout=5000)
    assert "Атлас" not in await content.inner_text()
    await directory.get_by_role("searchbox").fill("Проверить отчёт")
    await directory.locator('.ag-found[data-key*="Local"]').click()
    await content.locator(".am-panel").get_by_role("button", name="Проверить отчёт · В работе").wait_for(timeout=4000)
    await shot(page, f"{width}-office-staff")
    await open_legacy_team(page, "org")
    await content.get_by_role("heading", name="Структура по проектам").wait_for(timeout=5000)
    row = content.get_by_role("button").filter(has_text="Проверить отчёт")
    assert "Исполнитель Codex" in " ".join((await row.inner_text(timeout=4000)).split())
    assert "Remote" not in " ".join((await row.inner_text()).split())
    assert "Атлас" not in await content.inner_text()
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-office-projects")
    await row.click()
    await page.wait_for_url("**/#task:main:shared", timeout=5000)
    await page.keyboard.press("Escape")
    assert await window(page, "team").locator("aside [data-section='schedule']").count() == 1
    for section in ("flows", "approvals", "log", "access", "policy"):
        assert not await window(page, "team").locator(f"aside [data-section='{section}']").count()
    # Старые ссылки и шаблоны доступны и без включённых профилей.
    for section in ("flows", "schedule", "log", "assignment"):
        app = "broker" if section == "assignment" else "team"
        await page.goto(f"{served}/console/#{section}")
        node = window(page, app).locator(".content")
        await node.locator("h1:visible").first.wait_for(timeout=5000)
        assert "Атлас" not in await node.inner_text()
        assert "Утренняя планёрка" not in await node.inner_text()
    await page.goto(f"{served}/console/#access")
    await window(page, "team").get_by_role("region", name="Доступы к коннекторам").wait_for()
    await page.wait_for_url("**/#agents-live")
    await page.goto(f"{served}/console/#policy")
    await content.get_by_role("button", name="Сотрудники", exact=True).click()
    await content.get_by_text("Стартовые шаблоны Studio").click(timeout=5000)
    assert "Утренняя планёрка" in await content.inner_text()
    assert "Атлас" in await content.inner_text()
    assert problems == []


async def test_directory_keeps_office_when_studio_is_down(served, chromium):
    page, _ = await open_console(chromium, served, 375)
    await page.route(re.compile(r"/api/studio/team$"), lambda route: route.fulfill(status=503, json={}))
    await page.reload()
    directory = await open_directory(page, "s-1")
    await directory.get_by_text("Studio не отвечает", exact=False).wait_for(timeout=5000)
    await directory.locator('.ag-found[data-key*="s-1"]').wait_for()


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
    await scroll_to(page, ".desk-metrics")  # ниже экрана плитка не читается
    await widget.get_by_text("12,00 $", exact=True).wait_for()
    assert "15,00 $ за месяц" in await widget.inner_text()
    assert requests[0][1]["cookie"] == "synthetic=only-broker" and requests[0][1]["origin"] == base
    assert not {"authorization", "x-admin-key", "referer"} & requests[0][1].keys()
    await shot(page, f"{width}-owner-widget")
    await widget.click()
    app = window(page, "broker")
    content = app.locator(".content")
    await content.get_by_text("Beta", exact=True).wait_for()
    assert "false" not in (await content.inner_text()).splitlines()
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
    await page.reload()  # стол перечитывает расходы раз в минуту
    await scroll_to(page, ".desk-metrics")
    await page.locator(".desk-metric").filter(has_text="API · Вера").get_by_text("1,00 $", exact=True).wait_for()
    await shot(page, f"{width}-project-widget")
    assert not errors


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
    page, errors = await open_console(chromium, served, width, "#broker")
    page.set_default_timeout(6000)
    app = window(page, "broker")
    content = app.locator(".content")
    panel = app.locator(".inspector")
    await content.locator(".chart").wait_for()
    assert "false" not in (await content.inner_text()).splitlines()
    await shot(page, f"{width}-broker-usage")
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await content.get_by_text("Сценарии").click()
    await content.get_by_text("daily-report").click()
    async with page.expect_request(lambda req: "/broker/requests?" in req.url
                                   and "workflow=daily-report" in req.url and "tz=UTC" in req.url):
        await panel.get_by_role("button", name="Запросы по этой строке").click()
    table = content.get_by_role("table", name="Запросы Брокера")
    project_filter = table.get_by_role("button", name="Проект", exact=True)
    assert await project_filter.get_attribute("data-filtered") == "true"
    await project_filter.click()
    project = page.get_by_role("dialog", name="Проект", exact=True)
    assert await project.get_by_label("Сценарий", exact=True).input_value() == "daily-report"
    async with page.expect_request(lambda req: "/broker/requests?" in req.url
                                   and "workflow=daily-report" in req.url and "to=2026-12-07" in req.url
                                   and "tz=UTC" in req.url):
        await project.get_by_role("button", name="Применить").click()
    time_filter = table.get_by_role("button", name="Время", exact=True)
    assert await time_filter.get_attribute("data-filtered") == "true"
    await time_filter.click()
    time_menu = page.get_by_role("dialog", name="Время", exact=True)
    assert await time_menu.get_by_label("По дату", exact=True).input_value() == "2026-12-07"
    async with page.expect_request(lambda req: "/broker/requests?" in req.url
                                   and "workflow=daily-report" in req.url and "to=2026-12-07" in req.url
                                   and "tz=UTC" in req.url):
        await time_menu.get_by_role("button", name="Применить").click()
    await go(page, "broker", "usage")
    rendered = content.locator(".rendered")
    async with page.expect_request("**/studio/usage?start=*&end=*"):
        await rendered.get_by_role("button", name="7 дней", exact=True).click()
    await rendered.get_by_text("Даты", exact=True).click()
    await panel.locator("input").first.fill("2026-12-03")
    async with page.expect_request("**/usage?start=2026-12-03&end=2026-12-08"):
        await panel.get_by_text("Применить").click()
    async with page.expect_download() as download:
        await rendered.get_by_text("Дни в CSV").click()
    path = await (await download.value).path()
    assert len(path.read_text().splitlines()) == 8 and "provider_attempts" in path.read_text()
    assert "daily-report" not in path.read_text()
    await rendered.get_by_text("Операции", exact=True).click()
    await rendered.get_by_text("chat:fast", exact=True).click()
    await panel.get_by_text("Попытки у провайдеров", exact=True).wait_for()
    await panel.get_by_text("Модели для chat:fast").click()
    await rendered.get_by_text("Atlas", exact=True).wait_for()
    assert await rendered.get_by_label("Возможность").input_value() == "chat:fast"
    assert await rendered.locator(".record").count() == 1
    await rendered.get_by_text("Сбросить").click()
    await rendered.get_by_text("Orion", exact=True).wait_for()
    await shot(page, f"{width}-broker-models")
    await app.locator("[data-tab=pool][aria-pressed=false]").wait_for(state="attached")
    await app.locator("[data-tab=models][aria-pressed=true]").wait_for(state="attached")
    await rendered.get_by_label("Провайдер", exact=True).select_option("cloud")
    assert await rendered.locator(".record").count() == 1
    await rendered.get_by_text("Сбросить").click()
    await rendered.get_by_label("Возможность").select_option("vision")
    assert await rendered.locator(".record").count() == 1
    await rendered.get_by_text("Orion", exact=True).click()
    await panel.get_by_text("Копировать ID").wait_for()
    await panel.get_by_label("Закрыть карточку").click()
    await app.locator("[data-section=pool]").click()
    await content.get_by_text("23 из 24 работают", exact=True).wait_for()
    await content.locator("[data-pool-provider=gemini]").click()
    await content.get_by_role("button", name="Gemini fixture", exact=False).wait_for()
    await shot(page, f"{width}-broker-pool")
    assert not await content.locator("iframe, a[href*='/dashboard']").count()
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    assert not errors


@pytest.mark.parametrize("width", [375, 1280])
async def test_broker_and_vera_data(served, chromium, monkeypatch, width):
    monkeypatch.setitem(STUDIO["runtime"], "hourly", 0)
    page, errors = await open_console(chromium, served, width)
    page.set_default_timeout(4000)
    async def hub_setup(route):
        await route.fulfill(json={"projects": [{"key": "Demo-Site", "title": "Demo-Site"}], "upstreams": [
            {"id": 1, "project": "Demo-Site", "slug": "demo-off", "title": "Endpoint Off",
             "personal_hub": True, "enabled": False, "auth_kind": "bearer", "state": "off"},
        ]})

    async def personal_hub_status(route):
        await route.fulfill(json={"total": 3, "connected": 1, "ok": 0, "down": 0, "pending": 1,
                                 "not_connected": 2, "categories": [{"id": "demo", "title": "Демо", "connectors": [
            {"id": "Demo-Site/demo", "title": "Endpoint X", "enabled": True, "state": "pending"},
            {"id": "Demo-Site/demo-y", "title": "Endpoint Y", "enabled": True, "state": "no_secret"},
            {"id": "Demo-Site/demo-off", "title": "Endpoint Off", "enabled": False, "state": "off"},
        ]}]})

    await page.route("**/console/api/vera/hub/admin", hub_setup)
    await page.route("**/console/api/hub/status", personal_hub_status)
    await page.reload()
    for app in ("broker", "vera"):
        content = window(page, app).locator(".content")
        for section in STUDIO_SECTIONS[app]:
            await go(page, app, section)
            await content.locator("h1:visible").first.wait_for()
            assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), section
            if section == "usage":
                await content.get_by_text("Нет разбивки по операциям").wait_for()
                assert await content.locator(".chart").count() == 0
            if section == "sources":
                await content.get_by_text("Без лимита").wait_for()
                await content.get_by_text("Нужен повторный вход", exact=True).wait_for()
    screen = view(page, "connectors")
    await go(page, "office", "connectors")
    await screen.get_by_text("Демо", exact=False).first.wait_for(state="attached")
    await screen.get_by_text("Ещё нет проверки", exact=True).wait_for()
    await screen.get_by_text("Нужен ключ", exact=True).wait_for()
    office = window(page, "office")
    close = office.get_by_role("button", name="Закрыть карточку")
    for key, checks in (("Demo-Site/demo", 1), ("Demo-Site/demo-y", 0)):
        card = await open_connector(page, key)
        assert await card.get_by_role("button", name="Проверить сервер").count() == checks
        await close.click()
    await screen.get_by_role("button", name="Добавить сервер").click()
    await page.get_by_text("Новый сервер", exact=True).wait_for()
    await page.get_by_role("button", name="Отмена", exact=True).click()
    await screen.get_by_role("button", name="Добавить категорию").click()
    await page.get_by_text("Новая категория", exact=True).wait_for()
    await page.get_by_role("button", name="Отмена", exact=True).click()
    await screen.locator(".cn-row").filter(has_text="Endpoint Off").get_by_text("Выключен", exact=True).wait_for()
    row = await open_connector(page, "Demo-Site/demo-off")
    assert await row.get_by_role("button", name="Включить", exact=True).count() == 1
    await row.get_by_role("button", name="Настроить", exact=True).click()
    await page.get_by_text("Возьмите ключ в настройках сервиса", exact=False).wait_for()
    assert await page.get_by_text("Параметры сервера", exact=True).count() == 1
    await page.get_by_role("button", name="Отмена", exact=True).click()
    if await close.is_visible():
        await close.click()
    await screen.get_by_text("Служебное", exact=True).click()
    log = await open_connector(page, "hublog")
    await log.get_by_text("Вызовов через хаб ещё не было", exact=False).wait_for()
    assert await log.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert await screen.evaluate("e => e.scrollWidth <= e.clientWidth")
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
    for tab, content in [("Профиль", "Изменить агента"), ("Бюджет", "Расходы проекта"),
                         ("Обязанности", "Новая обязанность"), ("Инструменты", "Сохранить назначения"),
                         ("Контроль", "Последние решения")]:
        await panel.get_by_role("button", name=tab, exact=True).click()
        if tab == "Бюджет":
            budget = page.get_by_role("dialog", name="Расходы · Ирис", exact=True)
            await budget.get_by_role("button", name=content, exact=True).wait_for()
            await page.keyboard.press("Escape")
            await playwright.expect(budget).to_be_hidden()
            continue
        await panel.get_by_text(content, exact=True).wait_for()
        assert await panel.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), tab
    await panel.get_by_role("button", name="Обязанности", exact=True).click()
    add_duty = panel.get_by_role("button", name="Новая обязанность")
    await add_duty.click()
    fixed = page.get_by_role("dialog", name="Новая обязанность", exact=True)
    await playwright.expect(fixed.get_by_placeholder("Название обязанности")).to_be_focused()
    await playwright.expect(fixed.get_by_text("Ирис", exact=True)).to_be_visible()
    await fixed.locator("form > .row.end").get_by_role("button", name="Отмена", exact=True).click()
    await playwright.expect(fixed).to_be_hidden()
    await playwright.expect(add_duty).to_be_focused()
    await add_duty.click()
    await fixed.get_by_placeholder("Название обязанности").fill("Обязанность Ирис")
    await fixed.get_by_placeholder("Название события").fill("custom")
    await fixed.get_by_placeholder("Что сделать и какой результат вернуть").fill("Подготовь вывод")
    fixed_path = re.compile(r"/department/duties/[0-9a-f-]+$")
    await page.route(fixed_path, lambda route: route.fulfill(json={"rev": 1}), times=1)
    async with page.expect_response(fixed_path) as saved_duty:
        await fixed.get_by_role("button", name="Сохранить обязанность").click()
    request = (await saved_duty.value).request
    assert request.method == "POST"
    assert request.post_data_json["agent"] == "staff-iris" and request.post_data_json["rev"] == 0
    await playwright.expect(fixed).to_be_hidden()
    await open_legacy_team(page, "duties")
    await check("duties")
    await body.get_by_role("button", name="Новая обязанность").click()
    duty = page.get_by_role("dialog", name="Новая обязанность", exact=True)
    title = duty.get_by_placeholder("Название обязанности")
    await playwright.expect(title).to_be_focused()
    await title.fill("Проверка очереди")
    await duty.get_by_placeholder("Название события").fill("custom")
    await duty.locator("select").filter(has=page.locator('option[value="staff-iris"]')).select_option("staff-iris")
    await duty.get_by_placeholder("Что сделать и какой результат вернуть").fill("Проверь очередь и сообщи вывод")
    await duty.get_by_role("button", name="Сохранить обязанность").click()
    await playwright.expect(duty).to_be_hidden()
    await body.get_by_text("Проверка очереди", exact=True).wait_for()
    await check("duties")
    await body.get_by_role("button", name="Новая обязанность").click()
    await page.goto(f"{served}/console/#dispatch")
    await playwright.expect(duty).to_be_hidden()
    await body.get_by_role("button", name="Отправить событие").click()
    event_form = page.get_by_role("dialog", name="Отправить событие", exact=True)
    kind = event_form.get_by_placeholder("Название события")
    await playwright.expect(kind).to_be_focused()
    await kind.fill("custom")
    await event_form.get_by_role("button", name="Отправить", exact=True).click()
    await playwright.expect(event_form).to_be_hidden()
    await body.get_by_text("Выбор исполнителя", exact=True).wait_for()
    await check("dispatch")
    await body.get_by_role("button", name="Остановить").click()
    await body.locator(".dept-event .tag").filter(has_text="Остановлено").first.wait_for()
    existing_documents = ["doc-b", "doc-absent", "doc-a"]
    department_path = re.compile(r"/api/department$")

    async def department_with_grants(route):
        response = await route.fetch()
        data = await response.json()
        data["documents"] = [{"id": slug, "title": title, "rev": 1} for slug, title in (
            ("doc-a", "Первый в каталоге"), ("doc-b", "Второй в каталоге"), ("doc-new", "Добавляемый документ"),
        )]
        grant = next(grant for grant in data["grants"] if grant["id"] == "staff-iris")
        grant.update(rev=7, documents=existing_documents)
        await route.fulfill(response=response, json=data)

    await page.route(department_path, department_with_grants)
    await page.goto(f"{served}/console/#tools")
    await check("tools")
    await page.unroute(department_path, department_with_grants)
    assignments = body.locator(".dept-agent").filter(has_text="Ирис")
    await assignments.click()
    grants = page.get_by_role("dialog", name="Назначения · Ирис", exact=True)
    await playwright.expect(grants.get_by_role("checkbox").first).to_be_focused()
    await grants.get_by_role("button", name="Отмена", exact=True).click()
    await playwright.expect(assignments).to_be_focused()
    await assignments.click()
    await playwright.expect(grants.get_by_role("checkbox", name=re.compile("doc-absent"))).to_be_checked()
    await grants.get_by_role("checkbox", name=re.compile("Добавляемый документ")).check()
    grants_path = "**/api/department/grants/staff-iris"
    saving, finish = asyncio.Event(), asyncio.Event()

    async def save_grants(route):
        saving.set()
        await finish.wait()
        await route.fulfill(json={"rev": 8})

    await page.route(grants_path, save_grants, times=1)
    async with page.expect_response(grants_path) as saved_grants:
        await grants.get_by_role("button", name="Сохранить назначения", exact=True).click()
        try:
            await asyncio.wait_for(saving.wait(), timeout=5)
            await page.evaluate("location.hash = 'knowledge'")
            await playwright.expect(grants).to_be_hidden()
        finally:
            finish.set()
    request = (await saved_grants.value).request
    assert request.method == "POST"
    assert request.post_data_json == {
        "rev": 7, "tools": ["office.queue"], "documents": [*existing_documents, "doc-new"],
    }
    await check("knowledge")
    await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    await playwright.expect(page.locator("#toast")).not_to_contain_text("Назначения сохранены")
    await body.get_by_role("button", name="Новый документ").click()
    document = page.get_by_role("dialog", name="Новый документ", exact=True)
    title = document.get_by_placeholder("Название документа")
    await playwright.expect(title).to_be_focused()
    await title.fill("Инструкция")
    await document.get_by_label("Текст", exact=True).fill("Первая версия")
    await document.get_by_role("button", name="Создать документ").click()
    await body.get_by_role("button", name="Изменить").click()
    document = page.get_by_role("dialog", name="Изменить документ", exact=True)
    await document.get_by_label("Текст", exact=True).fill("Вторая версия")
    await document.get_by_role("button", name="Сохранить версию").click()
    await body.get_by_text("Версия 2", exact=True).wait_for()
    await check("knowledge")
    await body.get_by_role("button", name="История").click()
    await panel.locator("summary").filter(has_text="Версия 1").click()
    await panel.get_by_text("Первая версия", exact=True).wait_for()
    restore = panel.get_by_role("button", name="Взять за основу")
    await restore.click()
    await playwright.expect(document.get_by_label("Текст", exact=True)).to_have_value("Первая версия")
    await playwright.expect(document.get_by_text("Текущая версия · 2", exact=True)).to_be_visible()
    await document.get_by_role("button", name="Отмена", exact=True).click()
    await playwright.expect(document).to_be_hidden()
    await playwright.expect(restore).to_be_focused()
    await restore.click()
    doc_path = re.compile(r"/department/documents/[0-9a-f-]+$")
    saving, resume = asyncio.Event(), asyncio.Event()

    async def late_restore(route):
        saving.set()
        await resume.wait()
        await route.fulfill(json={"rev": 99})

    await page.route(doc_path, late_restore, times=1)
    async with page.expect_response(doc_path) as restored:
        await document.get_by_role("button", name="Сохранить версию").click()
        try:
            await asyncio.wait_for(saving.wait(), timeout=5)
            await page.evaluate("location.hash = 'dispatch'")
            await playwright.expect(document).to_be_hidden()
        finally:
            resume.set()
    assert (await restored.value).request.post_data_json == {
        "rev": 2, "title": "Инструкция", "text": "Первая версия",
    }
    await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    await playwright.expect(page.locator("#toast")).not_to_contain_text("Сохранена версия 99")
    await context.route(re.compile(r"/console/api/studio/(usage|runtime)"), studio_api)
    for app in ["office", "broker", "vera"]:
        await page.locator(f"#dock [data-id='{app}']").click()
        assert await window(page, app).locator("aside").get_by_role("button", name="События агентов").count() == 0
    await page.goto(f"{served}/console/#dispatch")
    await body.get_by_label("Источник события", exact=True).wait_for()
    assert errors == []


async def test_department_plan_run_shows_its_answer_without_a_broker_job(served, chromium):
    from dashboard.console.department import routing
    from dashboard.console.studio_team import engine
    from dashboard.console.studio_team import state as st
    from studio_kit import install_staff

    await install_staff()
    fixed = {"id": None, "rev": 0, "source": "schedule", "title": "Контроль", "agent": "staff-atlas", "prompt": "Отчёт"}
    event = await routing.accept("schedule", "plan", "hour", {}, fixed=fixed)
    await routing.record(event, "done", "result", "Готово", answer="Без изменений за час")
    plan = {**await st.require("plan", "health"), "title": "Ежечасный контроль"}
    run = await engine.enqueue(plan, "hour-run", "schedule")
    await engine.change(run, "done", "Без изменений", department=event["id"])
    context = await chromium.new_context(viewport={"width": 1280, "height": 830}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    page = await context.new_page()
    page.set_default_timeout(5500)
    await page.goto(f"{served}/console/#department")
    await open_legacy_team(page, "log")
    await window(page, "team").locator("button.record").filter(has_text="Ежечасный контроль").click()
    await page.locator(".note").get_by_text("Без изменений за час", exact=True).wait_for()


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
      window.view = liveView(root, () => api.boardQueue(), data => [document.createTextNode(data.title)]);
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
        rows = [{"room": "main", "task_id": f"T-{i}", "state": "needs_owner", "asks_owner": True,
                 "project": "P", "area": "personal", "title": f"Задача {i}", "age_s": 60} for i in range(40)]
        rows[0]["task_id"] = "T-held"
        rows[1]["title"] = title
        if title == "Устарело":
            paused.set()
            await asyncio.wait_for(resume.wait(), 20)
        await route.fulfill(json={"items": rows, "done_day": {"all": 0}, "completed_count": 0})

    async def detail(route):
        card = await (await route.fetch()).json()
        card["item"]["title"] = title
        card["events"] = [dict(card["events"][0], id=i, kind="progress", text=f"Шаг {i}") for i in range(25)]
        if title == "Закрыто":
            card["questions"] = []
        await route.fulfill(json=card)

    await page.route("**/api/queue/board", queue)
    await page.route("**/api/tasks/main/T-held", detail)
    page.on("request", lambda req: calls.append(req.url.split("/api/")[1]) if "/api/" in req.url else None)
    await page.goto(f"{served}/console/#tasks")
    board = view(page, "tasks")
    row = board.locator("[data-task=T-held]")
    await row.wait_for()
    # Observe only the later patch.
    await page.wait_for_load_state("networkidle")
    await page.evaluate("emit('hello', 10)")
    await row.focus()
    await page.evaluate("""() => {
      window.board = elFor('.board');
      window.item = elFor('[data-task=T-held]');
      window.changes = 0;
      new MutationObserver(records => { window.changes += records.length; })
        .observe(elFor('[data-view=tasks]'), {subtree:true, attributes:true, childList:true, characterData:true});
    }""")
    calls.clear()
    async with page.expect_response("**/api/queue/board"):
        await page.evaluate("emit('change', 11); emit('change', 11)")
    await page.wait_for_load_state("networkidle")
    assert [c for c in calls if c.startswith("queue")] == ["queue/board"]
    assert await row.evaluate("el => document.activeElement === el && changes === 0 && board.isConnected")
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
    covered = width == 375  # карточка на весь экран: доска за ней не читается и догоняет при возврате
    if not covered:
        await asyncio.wait_for(paused.wait(), 8)
    title = "После"
    await page.evaluate("streams[0].onerror(); streams[0].onerror()")
    await page.locator("body[data-streams='2']").wait_for(state="attached")
    assert await page.evaluate("streams[0].closed && streams[1].url === 'api/stream?after=12'")
    calls.clear()
    async with page.expect_response("**/api/tasks/main/T-held" if covered else "**/api/queue/board"):
        await page.evaluate("emit('hello', 12); emit('resync', 14); emit('change', 14)")
    if covered:
        resume.set()
    else:
        await board.locator("[data-task=T-1]").get_by_text("После", exact=True).wait_for(state="attached")
        async with page.expect_response("**/api/queue/board"):
            resume.set()
    await page.wait_for_load_state("networkidle")
    if covered:
        assert not [c for c in calls if c.startswith("queue")]
    else:
        assert await board.locator("[data-task=T-1] .title").inner_text() == "После"
    await card.get_by_role("heading", name="После", exact=True).wait_for()
    assert await field.input_value() == "Черновик"
    assert await field.evaluate("""el => el === field && document.activeElement === el &&
      el.selectionStart === 2 && el.selectionEnd === 4 && elFor('[data-card] details').open &&
      board.isConnected && item.isConnected && content.scrollTop === topBefore""")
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
    assert errors == []
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_live_desktop_opens_updated_task_and_keeps_answer(served, chromium, width):
    page, problems = await open_console(chromium, served, width, "")
    page.set_default_timeout(9000)
    desk = page.locator("#launcher")
    await page.locator("html[data-live=online]").wait_for(state="attached")
    await desk.get_by_label("Ответ", exact=True).fill("Черновик")
    await desk.locator("[data-vo-control=events]").click()
    await desk.locator("[data-vo-department-detail=events]").wait_for()
    await tasks.claim(room="main", task_id="fresh", agent="dot", session="Acer", lease_seconds=900,
                      title="Новое поручение")
    feed = desk.locator("[data-vo-department-detail=events] .vo-dept-leases")
    recent = feed.get_by_role("button").filter(has_text="Задача принята").filter(has_text="Новое поручение")
    await recent.wait_for()
    assert await recent.count() == 1
    assert await desk.get_by_label("Ответ", exact=True).input_value() == "Черновик"
    await recent.click()
    await page.wait_for_url("**/#task:main:fresh")
    await page.keyboard.press("Escape")
    await go(page, "office", "summary")
    assert await desk.get_by_label("Ответ", exact=True).input_value() == "Черновик"
    await desk.get_by_role("region", name="SLA", exact=True).get_by_role("button").filter(has_text="Разработка").click()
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
    archived = {**project, "id": 2, "name": "Archive", "is_active": False, "total_requests_used": 0}
    coverage = {"first": "2000-01-01T00:00:00Z", "last": None}
    report = {"scope": "owner", "from": "2026-12-01", "coverage": {"api": coverage, "jobs": coverage},
              "by_project": [{"project": "Atlas", "requests": 8, "cost_usd": 3.25}]}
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
                if url.endswith("/detail"):
                    await route.fulfill(json={**project, "project_key_prefix": "aib_fixture"})
                else:
                    await route.fulfill(json=[project, archived, {**project, "id": 3, "name": "vera"},
                                              {**project, "id": 4, "name": "office-executor", "daily_cost_cap_usd": 0}])
            else:
                calls.append(route.request.post_data_json)
                if len(calls) == 1:
                    project.update(version="1" * 64, daily_cost_cap_usd=4)
                    await route.fulfill(status=409, json={"detail": "Лимиты уже изменены."})
                else:
                    project.update(calls[-1])
                    await route.fulfill(json=project)
        elif url.endswith("/api/studio/broker/usage"):
            await route.fulfill(json=report)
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
    card = admin.get_by_role("button", name="Atlas", exact=True)
    await card.get_by_text("3,25 $", exact=True).wait_for()
    assert await admin.locator(".bp-grid").first.locator("strong").all_text_contents() == ["vera", "office-executor"]
    assert await admin.get_by_role("heading", name="Вера Студия").is_visible()
    assert await card.get_by_text("8", exact=True).is_visible()
    assert await admin.get_by_role("button", name="Archive", exact=True).get_by_text("Выключен").is_visible()
    assert not await admin.get_by_role("complementary", name="Настройки проекта").is_visible()
    await card.click()
    panel = admin.get_by_role("complementary", name="Настройки проекта")
    await panel.get_by_text("aib_fixture").wait_for()
    assert await panel.evaluate("""element => {
      const cell = Number.parseFloat(getComputedStyle(element.parentElement).gridTemplateColumns.split(' ').at(-1));
      return Math.abs(element.getBoundingClientRect().width - cell) < 2;
    }""")
    if width == 1280:
        assert (await panel.bounding_box())["x"] > (await card.bounding_box())["x"]
    elif width <= 375:
        assert not await card.is_visible()
    daily = admin.locator("[name=daily_cost_cap_usd]")
    await daily.fill("3.25")
    await app.locator("[data-section=pool]").click()
    await app.get_by_text("23 из 24 работают", exact=True).wait_for()
    await app.locator("[data-section=broker-admin]").click()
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
    await panel.get_by_role("button", name="Закрыть настройки").click()
    await card.wait_for()
    assert not await admin.locator("iframe").count() and not external and not errors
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
            "account": "test", "reference": "a", "quota_report": "low", "alive": True, "presence": "free"}
    person = {"agent": "test", "session": "Север", "tasks": [task], "assigned": [], "online": True,
              "done_7d": 0, "last_seen_at": "2026-12-16T09:58:01", "registration_reference": "a"}
    gone = {"status": "offline", "alive": False, "presence": "offline"}
    unknown = {key: value for key, value in base.items() if key not in ("alive", "presence")}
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
            {**unknown, "reference": "f", "label": "Студия", "model_family": "Новая",
             "configured_model": "Codex", "subscription": {**subscription, "verified": False}},
            {**base, "reference": "c", **gone},
            {**base, "reference": "d", "last_seen_at": "2026-12-16T09:55:00", **gone},
            {**base, "reference": "g", "label": "e0-smoke-a", **gone},
            {**base, "reference": "h", "label": "Давний", "last_seen_at": "2026-12-01T10:00:00", **gone},
        ],
    }
    await page.route(re.compile("/api/overview$"), lambda route: route.fulfill(json=data))
    await page.route("**/api/names", lambda route: route.fulfill(json={"test/север": "Север", "test/запад": "Запад"}))
    await page.route(re.compile("/api/studio/team$"), lambda route: route.fulfill(
        json={**STUDIO["team"], "agents": [{**ATLAS, "active": False}]}))
    await page.goto(f"{served}/console/?agents=1#department")
    team = window(page, "team")
    content = team.locator(".content")
    await content.locator(".ag-card").first.wait_for()
    assert await content.locator(".ag-card").count() == 5
    assert await content.locator(".ag-account").count() == 4
    assert await content.locator(".ag-family").count() == 4
    # Без поля присутствия человек остаётся на экране.
    assert await content.locator("[data-registration=f] .ag-presence").inner_text() == "Неизвестно"
    assert await content.locator(".ag-spec .ag-changed").inner_text() == "gpt-5.1"
    assert await content.locator("meter").count() == 2
    assert await content.locator(".ag-unknown").count() == 0
    copy = (await content.inner_text()).replace("\xa0", " ")
    for word in ("Север", "Восток", "64%", "Сброс", "Самоотчёт", "Ответила фактически",
                 "OpenAI", "Anthropic", "Новая", "Модель не сообщена", "Лимит меньше 15% · 1",
                 "Проверить макет страницы", "Подписка не подтверждена", "ещё не измерялся"):
        assert word in copy
    for word in ("Нет данных", "Учётка Офиса", "Не подтверждён", "Семейство не указано", "Скрыто в архиве", "2 мин", "5 мин"):
        assert word not in copy
    assert "Запад" in copy and "Атлас" not in copy and "gpt-4.1" not in copy and "Codex" not in copy
    assert await team.locator("aside [data-section]").evaluate_all(
        "items => items.map(x => x.dataset.section)") == ["agents-live", "agent-usage", "schedule", "automation"]
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-activity")
    await content.locator(".ag-card").first.scroll_into_view_if_needed()
    await shot(page, f"{width}-models")
    await content.locator("[data-session='Север']").click()
    await team.locator(".inspector").get_by_text("Паспорт сессии").wait_for()
    await page.keyboard.press("Escape")
    await page.goto(f"{served}/console/?agents=1#disconnected")
    await content.locator("[data-pulse=offline]").first.wait_for()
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
    await page.goto(f"{served}/console/?agents=1#duties")
    await content.get_by_role("heading", name="Роли и дежурства").wait_for()
    await content.get_by_text("Нет активных профилей Studio с дежурствами").wait_for()
    assert await content.locator(".ag-roles article").count() == 0
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-roles")
    await content.get_by_role("button", name="Память Веры").click()
    await page.wait_for_url("**#sources")
    assert not problems
    await page.context.close()


async def test_automation_expired_subscription_and_pending_probe(served, chromium):
    from dashboard.console.department import api as department
    from dashboard.console.studio_team import plans
    from studio_kit import install_staff

    await install_staff()
    await plans.save("trial", plans.Plan(
        rev=0, title="Пробное правило", steps=[plans.Step(agent="staff-iris", prompt="Тест")],
        trigger="daily", weekday=0, time="10:00", enabled=False), await plans.roster())
    await department.save_duty("trial-duty", department.Duty(
        rev=0, title="Пробное дежурство", agent="staff-iris", source="schedule",
        kind="daily", time="09:00", priority=100, prompt="Тест", enabled=False))
    async with get_session() as db:
        db.add(RoomEventSubscriptionRow(
            id="expired-test", principal="test-subscriber", room="main", event_name="task",
            status="active", expires_at=utc_naive_now() - timedelta(minutes=1),
            callback_url="https://example.test/hooks", encrypted_secret="synthetic"))

    page, problems = await open_console(chromium, served, 1280)
    requests = []
    releases = {origin: asyncio.Event() for origin in ("plan", "duty")}

    async def probe(route):
        origin = "duty" if "/duty/" in route.request.url else "plan"
        requests.append((origin, route.request.post_data_json))
        await releases[origin].wait()
        if origin == "duty":
            await route.fulfill(status=409, json={"detail": "Синтетический отказ пробы"})
        else:
            await route.fulfill(json={"state": "queued"})

    await page.route("**/api/automation/rules/plan/trial/test", probe)
    await page.route("**/api/automation/rules/duty/trial-duty/test", probe)
    try:
        await page.goto(f"{served}/console/?agents=1#automation")
        view = window(page, "team")
        expired = view.get_by_role("row").filter(has_text="test-subscriber")
        await playwright.expect(expired).to_contain_text("Срок истёк")
        await playwright.expect(expired.get_by_role("switch")).to_have_count(0)
        await page.keyboard.press("Tab")
        await expired.focus()
        assert await expired.evaluate("row => getComputedStyle(row).outlineStyle") == "solid"
        await expired.press("Enter")
        detail = view.locator(".auto-editor")
        await playwright.expect(detail).to_contain_text("СтатусСрок истёк")
        await detail.get_by_role("button", name="Закрыть", exact=True).click()

        trial = view.get_by_role("button", name="Пробный запуск: Пробное правило")
        await trial.click()
        await view.get_by_role("button", name="По времени", exact=True).click()
        await playwright.expect(trial).to_be_disabled()
        await trial.dispatch_event("click")
        releases["plan"].set()
        await playwright.expect(trial).to_be_enabled()

        duty = view.get_by_role("row").filter(has_text="Пробное дежурство")
        await duty.click()
        row_trial = duty.get_by_role("button", name="Пробный запуск: Пробное дежурство")
        editor_trial = detail.get_by_role("button", name="Пробный запуск", exact=True)
        await editor_trial.click()
        await playwright.expect(row_trial).to_be_disabled()
        await detail.get_by_role("button", name="Закрыть", exact=True).click()
        await duty.click()
        await playwright.expect(editor_trial).to_be_disabled()
        await editor_trial.dispatch_event("click")
        await row_trial.dispatch_event("click")
        releases["duty"].set()
        await page.get_by_text("Синтетический отказ пробы", exact=True).wait_for()
        await playwright.expect(editor_trial).to_be_enabled()
        await playwright.expect(row_trial).to_be_enabled()
        assert [origin for origin, _ in requests] == ["plan", "duty"]
        assert all(payload["request_id"] for _, payload in requests)
        assert not [problem for problem in problems if "status of 409" not in problem]
    finally:
        for release in releases.values():
            release.set()
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_empty_broker_sections(served, chromium, monkeypatch, width):
    monkeypatch.setitem(STUDIO, "team", {**STUDIO["team"], "agents": [], "plans": []})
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
        panel = page.get_by_role("dialog", name="Новый агент", exact=True)
        await panel.get_by_role("button", name="Создать агента", exact=True).wait_for()
        await panel.get_by_role("button", name="Закрыть", exact=True).click()
        await content.get_by_role("button", name="Каталог агентов", exact=True).click()
        team = window(page, "team")
        await team.get_by_role("heading", name="Работа агентов", exact=True).wait_for()
        await team.locator(".ag-directory .ag-found[data-kind=coordinator]").wait_for()
        await page.evaluate("location.hash = 'jobs'")
        await content.get_by_role("heading", name="Запросы", exact=True).wait_for()
        await content.get_by_text("Нет запросов по этим фильтрам.").wait_for()
        assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
        assert not writes and not errors
    finally:
        await page.context.close()


async def test_lease_renewal_neither_rereads_nor_marks_the_card_lost(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    await page.locator("#bar [data-live-status][data-state='online']").wait_for()
    await go(page, "office", "tasks")
    board = view(page, "tasks")
    # Доска должна получить захват через поток, иначе он может попасть в первый снимок и прийти в поток позже.
    await board.locator(".board").wait_for()
    held = await tasks.claim(room="main", task_id="T-lease", agent="codex", lease_seconds=900,
                             title="Продлеваемая задача")
    card = board.locator("[data-task='T-lease']")
    await card.wait_for(timeout=15000)
    assert await card.get_attribute("title") == "в работе"
    reads: list[str] = []
    page.on("request", lambda r: reads.append(r.url) if "/api/queue" in r.url else None)
    for _ in range(3):
        await tasks.update(room="main", task_id="T-lease", agent="codex",
                           fencing_token=held["fencing_token"], extend_seconds=900)
    # два цикла потока (2 с) и окно склейки: продления не перечитывают доску
    await page.wait_for_timeout(5000)
    assert reads == []
    assert await card.get_attribute("title") == "в работе"
    assert await page.evaluate("document.documentElement.dataset.live") == "online"
    async with page.expect_request(lambda r: "/api/queue" in r.url, timeout=15000):
        await tasks.update(room="main", task_id="T-lease", agent="codex",
                           fencing_token=held["fencing_token"], note="шаг после продлений")
    assert await card.get_attribute("title") == "в работе"
    assert problems == []
