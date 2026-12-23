"""Шапка входящих оставляет место карточкам и не запрашивает паспорт диспетчера."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_inbox_dispatch import add, event
from vera_shared.db.models_inbox import InboxItemRow

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_compact_inbox_keeps_first_item_in_view_without_dispatcher_poll(served, chromium, sqlite_db, width):
    receipt = {"decision": "memory", "reason": "Нужен ответ", "dispatcher_reaction": "needs_owner"}
    await add(sqlite_db, event(1), InboxItemRow(source_kind="event", source_ref="1", status="decided",
                                                reaction="no_action", kv_receipt=receipt, steps=[]))
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce",
                                         is_mobile=width < 500, has_touch=width < 500)
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    dispatcher_requests = []

    async def unexpected_route(route):
        dispatcher_requests.append(route.request.url)
        await route.fulfill(json={"status": "active"})

    await context.route("**/console/api/inbox/dispatcher-route", unexpected_route)
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        await page.goto(f"{served}/console/#inbox")
        view = browser.view(page, "inbox")
        first = view.locator(".inbox-item > summary").first
        await expect(first).to_be_visible()
        assert await first.evaluate("el => el.getBoundingClientRect().top < innerHeight / 2")
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        await expect(view.get_by_text("Маршрут диспетчера")).to_have_count(0)
        await expect(view.get_by_role("searchbox")).to_be_visible()
        await expect(view.get_by_role("button", name="Открыть доску задач")).to_be_visible()
        filters = view.get_by_role("button", name="Фильтры", exact=True)
        project = view.get_by_label("Проект", exact=True)
        await expect(project).to_be_hidden()
        await browser.shot(page, f"{width}-inbox-compact")

        await filters.click()
        await expect(filters).to_have_attribute("aria-expanded", "true")
        await expect(project).to_be_visible()
        await expect(view.get_by_label("Сортировка по дате")).to_be_visible()
        async with page.expect_response(re.compile(r"/console/api/inbox(?:\?|$)")):
            await page.get_by_role("button", name="Обновить раздел").click()
        await expect(project).to_be_visible()
        await filters.click()
        await expect(project).to_be_hidden()
        assert not dispatcher_requests
    finally:
        await context.close()
