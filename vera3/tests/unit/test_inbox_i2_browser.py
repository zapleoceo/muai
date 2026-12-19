"""I2: экран «Входящие» — фильтры реакции и «ждёт меня», SLA в шапке, правила диспетчера, действия строки."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

AT = "2026-12-15T04:00:00"
SLA = {"target_ms": 15000, "decided": 20, "late": 2, "in_time_share": 0.9, "median_ms": 4200, "waiting": 1}


def row(ident, reaction, waits, **extra):
    return {"id": ident, "source": "gmail", "at": AT, "title": f"Письмо {ident}", "text": "Текст", "decision": "action",
            "reason": "Ждут ответа", "importance": 0, "project": None, "topics": [], "context": [], "memory": "",
            "task": None, "can_create": False, "waits": waits, "can_expect": extra.get("can_expect", False),
            "mark": {"reaction": reaction, "status": "decided", "decision_ms": 3400, "sla_state": "in_time", **extra}}


ROWS = [row("1", "security_alert", True, item_id=11, system="bybit", account="main", can_expect=True), row("2", "spam", False), row("3", "to_finance", False, tx_id=7)]


async def test_i2_filters_sla_rules_and_actions(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    calls, saved, expected, reverted = [], [], [], []

    async def inbox(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.endswith("/rules/revert"):
            reverted.append(True)
            await route.fulfill(json={"text": "Рассылки в шум"})
        elif path.endswith("/rules"):
            if request.method == "PUT":
                saved.append(request.post_data_json["text"])
            await route.fulfill(json={"text": "Рассылки в шум"})
        elif path.endswith("/expected"):
            expected.append([path, request.post_data_json])
            await route.fulfill(json={"owner_action_id": 5})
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
    await view.get_by_text("SLA решения: 90% за 15 с · медиана 4.2 с · опозданий 2 · ждут вас 1").wait_for()

    async with page.expect_response(lambda r: "waiting=1" in r.url):
        await view.get_by_role("button", name="Ждёт меня").click()
    assert await view.locator(".inbox-item:not([hidden])").count() == 1
    await view.get_by_text("Ждёт вас · Безопасность · 3.4 с").wait_for()
    await view.get_by_role("button", name="Сбросить").click()
    await view.get_by_role("button", name="Лента", exact=True).click()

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
    # Доступность действия: у спама и у ленты без D2 кнопки «Это ожидаемо» нет.
    await view.locator('[data-id="2"] summary').click()
    assert await view.locator('[data-id="2"] [data-action=expected]').is_hidden()
    await view.locator('[data-id="1"] [data-action=expected]').click()
    await view.get_by_label("Какое действие ожидалось").fill("смена пароля")
    await view.locator('[data-id="1"] [data-action=expected]').click()
    await view.get_by_text("Отмечено как ожидаемое").wait_for()
    assert expected == [["/console/api/inbox/items/11/expected",
                         {"system": "bybit", "account": "main", "action": "смена пароля"}]]

    await view.get_by_text("Правила диспетчера", exact=True).click()
    box = view.get_by_label("Правила диспетчера")
    await box.wait_for()
    await page.wait_for_function("document.querySelector('.inbox-rules textarea').value === 'Рассылки в шум'")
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


async def test_i2_expected_unavailable_without_d2(served, chromium):
    """D2 не принят: кнопки нет даже у уведомления безопасности; фильтр и черновик живут между обновлениями."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    calls = []

    async def inbox(route):
        query = parse_qs(urlsplit(route.request.url).query)
        calls.append(query)
        items = [{**ROWS[0], "can_expect": False}]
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
    assert await view.locator('[data-id="1"] [data-action=expected]').is_hidden()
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
        await page.get_by_role("button", name="Обновить раздел").click()
    assert await search.input_value() == "письмо"
    assert await search.evaluate("el => el === document.activeElement")
    assert await view.get_by_role("button", name="Ждёт меня").get_attribute("aria-pressed") == "true"
    assert abs(await content.evaluate("el => el.scrollTop") - before) < 2
    await context.close()
