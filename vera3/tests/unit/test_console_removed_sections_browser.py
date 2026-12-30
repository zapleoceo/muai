"""Разделов «Сейчас», «Дашборд» и «Сайты» в меню Офиса нет, старые ссылки открывают живые разделы."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect

pytestmark = pytest.mark.asyncio
served = browser.served
chromium = browser.chromium
GONE = ("agents-now", "office-telemetry", "sites")
ANALYTICS = {"available": True, "host": "zapleo.com", "days": 7, "hosts": ["zapleo.com", "example.com"], "visits": 17,
             "views": 42, "pages": [{"name": "/", "views": 30, "visits": 12}], "referrers": [], "countries": [],
             "vitals": {"lcp_ms": 2400, "inp_ms": 180, "cls": 0.05, "fcp_ms": None, "ttfb_ms": 90},
             "vitals_error": None, "hint": None, "fetched_at": "2026-12-25T10:00:00"}


@pytest.mark.parametrize("width", [375, 1280])
async def test_old_link_opens_tasks_and_no_menu_names_the_sections(served, chromium, width) -> None:
    page, errors = await browser.open_console(chromium, served, width, "#agents-now")
    try:
        await expect(browser.view(page, "tasks").locator(".board")).to_be_visible()
        await page.wait_for_url("**/#tasks")
        office = browser.window(page, "office")
        # раздел «Задачи» в меню есть, поэтому пустой счёт ниже не означает незагруженное меню
        await expect(office.locator("[data-section=tasks], option[value=tasks]").first).to_be_attached()
        for key in GONE:
            await expect(page.locator(f"[data-section={key}], option[value={key}]")).to_have_count(0)
        sections = await page.evaluate("""async () => {
          const {menuSections, parseRoute} = await import('./static/js/apps.js');
          return [menuSections('office', true).map(([key]) => key), ['agents-now', 'office-telemetry', 'sites', 'cloudflare'].map(parseRoute)];
        }""")
        assert not set(GONE) & set(sections[0]) and {"inbox", "tasks", "connectors", "office-journal"} <= set(sections[0])
        assert [route["section"] for route in sections[1]] == ["tasks", "sla", "connectors", "connectors"]
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{width}-agents-now-old-link")

        await page.keyboard.press("Control+k")
        await page.get_by_role("searchbox", name="Поиск", exact=True).fill("Офис ·")
        await expect(office.get_by_role("button", name="Офис · Задачи")).to_be_visible()
        for title in ("Сейчас", "Дашборд", "Сайты"):
            await expect(office.get_by_role("button", name=f"Офис · {title}")).to_have_count(0)
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_watch_of_the_virtual_office_opens_problem_tasks(served, chromium, width) -> None:
    page, errors = await browser.open_console(chromium, served, width)
    try:
        office = page.locator("#launcher .vo-office")
        watch = office.locator("[data-vo-station=watch]")
        await expect(watch.locator("strong")).to_have_text(re.compile(r"^\d+$"))
        await watch.click()
        await browser.shot(page, f"{width}-virtual-office-watch")
        await office.locator("[data-vo-dept-window=watch]").click()
        await page.wait_for_url("**/#tasks")
        await expect(browser.view(page, "tasks").locator("[data-column=stuck]")).to_be_in_viewport()
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.parametrize("link", ["#sites", "#cloudflare"])
async def test_sites_live_inside_connectors(served, chromium, width, link) -> None:
    page, errors = await browser.open_console(chromium, served, width)
    asked: list[str] = []

    async def analytics(route) -> None:
        asked.append(route.request.url)
        await route.fulfill(json=ANALYTICS)

    try:
        await page.route(re.compile(r"/console/api/sites\?"), analytics)
        await page.evaluate("link => { location.hash = link; }", link)
        await page.wait_for_url("**/#connectors")
        screen = browser.view(page, "connectors")
        office = browser.window(page, "office")
        block = office.locator(".inspector [data-connector=sites]")
        await expect(screen.locator(".cn-row[data-key=slack]")).to_be_attached()
        await expect(office.locator(".inspector").get_by_role("heading", name="Cloudflare", exact=True)).to_be_in_viewport()
        await expect(block.locator("form[data-cloudflare=connect]")).to_be_visible()
        await expect(block.get_by_role("heading", name="Страницы")).to_be_visible()
        await expect(block).to_contain_text("2400 мс")
        await browser.shot(page, f"{width}-connectors-sites")
        await block.get_by_role("button", name="30 дн").click()
        await expect(block.get_by_role("button", name="30 дн")).to_have_attribute("aria-pressed", "true")
        async with page.expect_response(re.compile(r"api/sites\?.*example\.com")):
            await block.get_by_label("Сайт", exact=True).select_option("example.com")
        assert "days=30" in asked[-1]
        assert await browser.no_sideways_scroll(page)
        assert await screen.evaluate("node => node.scrollWidth <= node.clientWidth")
        assert await block.evaluate("node => node.scrollWidth <= node.clientWidth")

        # другая карточка занимает его место, после неё токен не потерян
        await block.get_by_label("Токен Cloudflare").fill("draft")
        await office.get_by_role("button", name="Закрыть карточку").click()
        listener = await browser.open_connector(page, "listener")
        await listener.get_by_role("button", name="Подтвердить устройство").click()
        await expect(block).to_have_count(0)
        await listener.get_by_role("button", name="Отмена").click()
        await office.get_by_role("button", name="Закрыть карточку").click()
        await screen.get_by_text("Служебное", exact=True).click()
        await browser.open_connector(page, "sites")
        await expect(block.get_by_label("Токен Cloudflare")).to_have_value("draft")
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_connectors_are_read_again_on_return_after_half_a_minute(served, chromium, width) -> None:
    page, errors = await browser.open_console(chromium, served, width, "#connectors")
    row = {"key": "slack", "title": "Slack", "state": "connected", "active": 1, "usable": 1, "connect": "/sources/slack"}

    async def rows(route) -> None:
        await route.fulfill(json=[row])

    try:
        await page.route(re.compile(r"/console/api/connectors$"), rows)
        await page.reload()
        screen = browser.view(page, "connectors")
        state = screen.locator(".cn-row[data-key=slack] .cn-status")
        await expect(state).to_have_text("Подключён")
        await screen.get_by_text("Служебное", exact=True).click()
        token = (await browser.open_connector(page, "sites")).get_by_label("Токен Cloudflare")
        await token.fill("draft")
        await page.evaluate("location.hash = 'tasks'")
        await expect(browser.view(page, "tasks").locator(".board")).to_be_visible()
        row["state"] = "expired"
        await page.evaluate("() => { const now = Date.now; Date.now = () => now() + 31000; }")
        await page.evaluate("location.hash = 'connectors'")
        await expect(state).to_have_text("Нужен вход")
        await browser.open_connector(page, "sites")
        await expect(token).to_have_value("draft")
        assert errors == []
    finally:
        await page.context.close()


async def test_dashboard_link_opens_the_office_figures(served, chromium) -> None:
    page, errors = await browser.open_console(chromium, served, 1280, "#office-telemetry")
    try:
        await page.wait_for_url("**/#sla")
        await expect(browser.view(page, "sla").get_by_role("heading", name="Все задачи Офиса по дням")).to_be_visible()
        assert errors == []
    finally:
        await page.context.close()


async def test_time_words(served, chromium) -> None:
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async () => {
          const {lasting, utcMs} = await import('./static/js/format.js');
          return [[30e3, 72e5 + 6e5, 27 * 36e5].map(ms => lasting(ms).replaceAll('\\u00a0', ' ')),
            utcMs('1970-01-01T00:00:01'), utcMs(null), utcMs('нет')];
        }""")
        assert found == [["меньше минуты", "2 ч 10 мин", "1 д 3 ч"], 1000, None, None]
        assert errors == []
    finally:
        await page.context.close()
