"""I2: экран «Входящие» — фильтры реакции и «ждёт меня», SLA в шапке, правила диспетчера, действия строки."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_live_state_browser import STREAM

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

AT = "2026-12-15T04:00:00"
SLA = {"target_ms": 30000, "decided": 20, "late": 2, "in_time_share": 0.9, "median_ms": 4200, "waiting": 1}


def row(ident, reaction, waits, **extra):
    return {"id": ident, "source": "gmail", "at": AT, "title": f"Письмо {ident}", "text": "Текст", "decision": "action",
            "reason": "Ждут ответа", "importance": 0, "project": None, "topics": [], "context": [], "memory": "",
            "task": None, "can_create": False, "waits": waits,
            "mark": {"reaction": reaction, "status": "decided", "decision_ms": 3400, "sla_state": "in_time", **extra}}


ROWS = [row("1", "security_alert", True, item_id=11, system="bybit", account="main"), row("2", "spam", False), row("3", "to_finance", False, tx_id=7)]


async def test_i2_filters_sla_rules_and_actions(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    calls, saved, reverted = [], [], []

    async def inbox(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.endswith("/rules/projects"):
            await route.fulfill(json={"projects": []})
        elif path.endswith("/rules/revert"):
            reverted.append(True)
            await route.fulfill(json={"text": "Рассылки в шум"})
        elif path.endswith("/rules"):
            if request.method == "PUT":
                saved.append(request.post_data_json["text"])
            await route.fulfill(json={"text": "Рассылки в шум"})
        else:
            query = parse_qs(urlsplit(request.url).query)
            calls.append(query)
            items = [r for r in ROWS if query.get("reaction", [r["mark"]["reaction"]])[0] == r["mark"]["reaction"]
                     and (not query.get("waiting") or r["waits"])]
            await route.fulfill(json={"sources": [], "next": None, "items": items, "owners": {},
                                      "counts": {"pending": 0, "action": 3, "memory": 0, "noise": 0, "work": 0,
                                                 "open": 0, "unclaimed": 0, "stuck": 0},
                                      "sla": SLA, "automation": {"enabled": True, "detail": ""}})

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Лента", exact=True).click()
    await view.locator(".inbox-item").first.wait_for()
    sla = view.locator(".inbox-sla summary")
    await expect(sla).to_have_text("SLA 90%")
    await sla.click()
    await view.get_by_text("SLA решения: 90% за 30 с · медиана 4.2 с · опозданий 2 · ждут вас 1").wait_for()
    await sla.click()

    async with page.expect_response(lambda r: "waiting=1" in r.url):
        await view.get_by_role("button", name="Ждёт меня").click()
    assert await view.locator(".inbox-item:not([hidden])").count() == 1
    await view.get_by_text("Ждёт вас · Безопасность · 3.4 с").wait_for()
    await view.get_by_role("button", name="Сбросить").click()
    await view.get_by_role("button", name="Лента", exact=True).click()

    await view.get_by_role("button", name="Фильтры", exact=True).click()
    async with page.expect_response(lambda r: "reaction=spam" in r.url):
        await view.get_by_label("Реакция диспетчера").select_option("spam")
    assert await view.locator(".inbox-item:not([hidden])").count() == 1
    await view.get_by_role("button", name="Сбросить").click()
    await view.get_by_role("button", name="Лента", exact=True).click()
    await view.locator(".inbox-item").nth(2).wait_for()

    await view.locator('[data-id="3"] summary').click()
    await view.locator('[data-id="3"] [data-action=transaction]').wait_for()
    await view.locator('[data-id="1"] summary').click()
    assert not await view.locator('[data-id="1"] [data-action=transaction]').count()
    await view.locator('[data-id="1"] [data-action=reply]').click()
    draft = view.locator('[data-id="1"] textarea[aria-label="Черновик"]')
    await draft.fill("Спасибо, отвечу завтра")
    assert await draft.input_value() == "Спасибо, отвечу завтра"
    # Без признака тревоги из D2 действие не показывается.
    await view.locator('[data-id="2"] summary').click()
    assert await view.get_by_role("button", name="Это ожидаемо").count() == 0

    await view.get_by_text("Правила диспетчера", exact=True).click()
    box = view.get_by_label("Правила диспетчера")
    await box.wait_for()
    await expect(box).to_have_value("Рассылки в шум")
    await box.fill("Рассылки в шум; банк важно")
    await view.get_by_role("button", name="Сохранить правила").click()
    await view.get_by_text("Сохранено").wait_for()
    assert saved == ["Рассылки в шум; банк важно"]
    await view.get_by_role("button", name="Вернуть прежние").click()
    await view.get_by_text("Возвращено").wait_for()
    assert reverted == [True]
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not problems
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_project_rule_editor_keeps_the_selected_scope_on_late_responses(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    rules = {"": "Общие правила", "vera": "Сохранить историю Веры", "veranda": "Платежи в память"}
    prior = rules["veranda"]
    wait_read, wait_save, wait_revert = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writes = []

    async def inbox(route):
        request = route.request
        url = urlsplit(request.url)
        if url.path.endswith("/rules/projects"):
            await route.fulfill(json={"projects": [{"key": "vera", "label": "Вера"},
                                                   {"key": "veranda", "label": "Веранда"}]})
        elif url.path.endswith("/rules/revert"):
            key = request.post_data_json["project"]
            writes.append(("POST", key))
            await wait_revert.wait()
            rules[key] = prior
            await route.fulfill(json={"project": key, "text": rules[key]})
        elif url.path.endswith("/rules") and request.method == "PUT":
            key = request.post_data_json["project"]
            writes.append(("PUT", key))
            rules[key] = request.post_data_json["text"]
            await wait_save.wait()
            await route.fulfill(json={"project": key, "text": rules[key]})
        elif url.path.endswith("/rules"):
            key = parse_qs(url.query).get("project", [""])[0]
            if key == "vera":
                await wait_read.wait()
            await route.fulfill(json={"project": key or None, "text": rules[key]})
        else:
            await route.fulfill(json={"sources": [], "next": None, "items": [], "owners": {},
                                      "counts": {}, "sla": SLA, "automation": {"enabled": True}})

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    try:
        await page.goto(f"{served}/console/#inbox")
        view = browser.view(page, "inbox")
        await view.get_by_role("button", name="Фильтры", exact=True).click()
        await view.get_by_text("Правила диспетчера", exact=True).click()
        field = view.get_by_label("Правила диспетчера", exact=True)
        project = view.get_by_label("Область правил")
        await expect(field).to_have_value(rules[""])

        async with page.expect_request(lambda req: req.url.endswith("/rules?project=vera")):
            await project.select_option("vera")
        await expect(field).to_be_disabled()
        await project.select_option("veranda")
        await expect(field).to_have_value(prior)
        async with page.expect_response(lambda resp: resp.url.endswith("/rules?project=vera")) as late_read:
            wait_read.set()
        await (await late_read.value).finished()
        await page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        await expect(field).to_have_value(prior)

        await field.fill("Уведомления об оплате сохранять в памяти")
        async with page.expect_request(lambda req: req.method == "PUT" and req.url.endswith("/rules")):
            await view.get_by_role("button", name="Сохранить правила").click()
        await project.select_option("")
        await expect(field).to_have_value(rules[""])
        async with page.expect_response(lambda resp: resp.request.method == "PUT") as late_save:
            wait_save.set()
        await (await late_save.value).finished()
        await page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        await expect(field).to_have_value(rules[""])

        await project.select_option("veranda")
        await expect(field).to_have_value("Уведомления об оплате сохранять в памяти")
        async with page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/rules/revert")):
            await view.get_by_role("button", name="Вернуть прежние").click()
        await project.select_option("")
        await expect(field).to_have_value(rules[""])
        await project.select_option("veranda")
        await expect(field).to_be_disabled()
        wait_revert.set()
        await expect(field).to_have_value(prior)
        assert writes == [("PUT", "veranda"), ("POST", "veranda")]
        await expect(view.get_by_label("Проект", exact=True)).to_have_value("")
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    finally:
        wait_read.set()
        wait_save.set()
        wait_revert.set()
        await context.close()


async def test_i2_draft_and_filter_survive_refresh(served, chromium):
    """Фильтр и черновик живут между обновлениями."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    calls = []

    async def inbox(route):
        query = parse_qs(urlsplit(route.request.url).query)
        calls.append(query)
        items = [ROWS[0]]
        await route.fulfill(json={"sources": [], "next": None, "items": items, "owners": {},
                                  "counts": {"pending": 0, "action": 1, "memory": 0, "noise": 0, "work": 0,
                                             "open": 0, "unclaimed": 0, "stuck": 0},
                                  "sla": SLA, "automation": {"enabled": True, "detail": ""}})

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Лента", exact=True).click()
    await view.get_by_role("button", name="Ждёт меня").click()
    await view.locator('[data-id="1"] summary').click()
    assert await view.get_by_role("button", name="Это ожидаемо").count() == 0
    await view.locator('[data-id="1"] [data-action=reply]').click()
    draft = view.locator('[data-id="1"] textarea[aria-label="Черновик"]')
    await draft.fill("черновик")
    async with page.expect_response(re.compile(r"/api/inbox")):
        await page.get_by_role("button", name="Обновить раздел").click()
    assert await draft.input_value() == "черновик"
    assert await view.get_by_role("button", name="Ждёт меня").get_attribute("aria-pressed") == "true"
    assert calls[-1].get("waiting") == ["1"]
    await context.close()


async def test_i2_refresh_keeps_filter_focus_and_scroll(served, chromium):
    """Живое обновление не сбрасывает фильтр «Ждёт меня», фокус в поиске и прокрутку длинной ленты."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    await context.add_init_script(STREAM)
    rows = [row(str(n), "needs_owner", True) for n in range(1, 41)]

    async def inbox(route):
        await route.fulfill(json={"sources": [], "next": None, "items": rows, "owners": {},
                                  "counts": {"pending": 0, "action": 40, "memory": 0, "noise": 0, "work": 0,
                                             "open": 0, "unclaimed": 0, "stuck": 0},
                                  "sla": SLA, "automation": {"enabled": True, "detail": ""}})

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Лента", exact=True).click()
    await page.evaluate("emit('hello', 1)")
    await view.get_by_role("button", name="Ждёт меня").click()
    await view.locator('[data-id="40"]').wait_for()
    search = view.get_by_role("searchbox")
    await search.fill("письмо")
    content = page.locator(".win[data-win='office'] .content")
    await content.evaluate("el => { el.scrollTop = 400; }")
    before = await content.evaluate("el => el.scrollTop")
    assert before > 0
    await search.evaluate("el => el.focus({preventScroll:true})")
    async with page.expect_response(re.compile(r"/api/inbox")):
        await page.evaluate("emit('change', 2)")
    assert await search.input_value() == "письмо"
    assert await search.evaluate("el => el === document.activeElement")
    assert await view.get_by_role("button", name="Ждёт меня").get_attribute("aria-pressed") == "true"
    assert abs(await content.evaluate("el => el.scrollTop") - before) < 2
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_i2_find_open_number_source_and_project(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    request_seen = []
    incoming = {
        **row("office:main:vera-inbox-627542", "assign", False),
        "source": "office", "event_number": "627542", "project": "veranda",
        "origin": {"channel": "telegram", "party": "Alex · Cafe", "url": "https://t.me/PublicExample/17"},
        "task": {"task_id": "vera-inbox-627542", "room": "main", "group": "unclaimed", "state": "unassigned",
                 "state_label": "Никто не взял", "next": "Найти контакты"},
    }

    async def inbox(route):
        query = parse_qs(urlsplit(route.request.url).query)
        request_seen.append(query)
        await route.fulfill(json={
            "sources": [{"id": "telegram", "title": "Telegram"}], "projects": ["veranda", "other"], "next": None,
            "items": [incoming], "owners": {},
            "counts": {"pending": 0, "action": 0, "memory": 0, "noise": 0, "work": 0,
                       "open": 1, "unclaimed": 1, "working": 0, "waiting": 0, "stuck": 0},
            "sla": SLA, "automation": {"enabled": True, "detail": ""},
        })

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    card = view.locator(".inbox-item")
    await expect(card.get_by_text("№627542")).to_be_visible()
    async with page.expect_response(lambda r: parse_qs(urlsplit(r.url).query).get("q") == ["№627542"]):
        await view.get_by_role("searchbox").fill("№627542")
    assert request_seen[-1]["decision"] == ["open"]
    await view.get_by_role("button", name="Фильтры", exact=True).click()
    async with page.expect_response(lambda r: "oldest=1" in r.url):
        await view.get_by_label("Сортировка по дате").select_option("1")
    async with page.expect_response(lambda r: "project=veranda" in r.url):
        await view.get_by_label("Проект").select_option("veranda")
    async with page.expect_response(lambda r: "decision=unclaimed" in r.url):
        await view.get_by_role("button", name=re.compile("Без исполнителя")).click()
    await card.locator("summary").click()
    await expect(card.get_by_text("Источник: Telegram · Alex · Cafe")).to_be_visible()
    await expect(card.get_by_role("link", name="Открыть переписку")).to_have_attribute("href", "https://t.me/PublicExample/17")
    await expect(card.get_by_role("link", name="Открыть сообщение")).to_have_attribute("href", "#event:627542")
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    await context.close()
