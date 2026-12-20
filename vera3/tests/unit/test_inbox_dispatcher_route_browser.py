"""The Inbox shows the live dispatch route without adding a separate Office page."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_inbox_route_disclosure_updates_and_opens_broker(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 825}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    data = {"status": "active", "mode": "live", "queue": "agent.custom", "alive": True, "version": 5,
            "steps": [{"provider": "codex-sub", "model": "codex-sub/chosen", "follow_latest": True},
                      {"provider": "claude-sub", "model": "claude-sub/pin", "follow_latest": False},
                      {"provider": "gemini", "model": "fallback", "tier": "free"}]}

    async def office_route(request):
        await request.fulfill(json=data)

    await context.route(re.compile(r"/console/api/inbox/dispatcher-route$"), office_route)
    async def queues(request):
        await request.fulfill(json=[])

    await context.route(re.compile(r"/console/api/studio/broker/queues$"), queues)
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        await page.goto(f"{served}/console/#inbox")
        office = page.locator("[data-win=office]")
        route = office.locator(".inbox-route")
        summary = route.locator("summary")
        await expect(summary.get_by_text("agent.custom · v5 · Включена")).to_be_visible()
        await expect(route.get_by_text("codex-sub · Автообновление · резерв chosen")).to_be_hidden()
        await summary.click()
        await expect(route.get_by_text("codex-sub · Автообновление · резерв chosen")).to_be_visible()
        await expect(route.get_by_text("claude-sub/pin · Фиксирована")).to_be_visible()
        await expect(route.get_by_text("gemini · fallback · бесплатно")).to_be_visible()
        assert await route.evaluate("el => el.scrollWidth <= el.clientWidth")

        data.update(status="broker_unavailable", steps=[], version=None, alive=False)
        await office.get_by_role("button", name="Обновить раздел").click()
        await expect(summary.get_by_text("Данные Брокера недоступны", exact=False)).to_be_visible()
        await expect(route.get_by_text("codex-sub · Автообновление · резерв chosen")).to_have_count(0)

        await route.get_by_role("button", name="Настроить в Брокере").click()
        await expect(page.locator("[data-win=broker] [data-view=queues]")).to_be_visible()
    finally:
        await context.close()
