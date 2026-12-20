"""Паспорт диспетчера в окне «Агенты», проверка Chromium."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium

BASE = {
    "name": "Server_Dispatcher", "mode": "live", "requested_mode": "live", "available": True, "alive": True,
    "host": "Vera 3 / vera3-dispatcher", "room_status": "ready", "pulse_at": "2026-12-20T03:19:58",
    "pulse_source": "dispatcher_runtime", "queue_name": "agent.office", "queue": 4, "model": "model-from-result",
    "model_at": "2026-12-20T03:19:57", "last_result_at": "2026-12-20T03:19:57", "window_h": 24,
    "target_s": 60, "total": 10, "within": 9, "share_pct": 90, "p50_s": 8, "p90_s": 40,
    "misses": {"timeout": 1}, "errors": [],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_dispatcher_passport_layout_and_truthful_liveness(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 830}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    state = dict(BASE)

    async def agents(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "dispatcher": state,
                                 "counters": {"alive": 0, "busy": 0, "unassigned_cards": 0}, "accounts": []})

    async def queue(route):
        await route.fulfill(json=[{"name": "agent.office", "active_version": 2, "versions": [
            {"version": 1, "steps": [{"provider": "inactive-provider"}]},
            {"version": 2, "steps": [{"provider": "codex", "model": "configured-primary"},
                                     {"provider": "gemini", "model": "configured-fallback", "tier": "free"}]},
        ]}])

    await context.route(re.compile(r"/console/api/agents$"), agents)
    await context.route(re.compile(r"/console/api/studio/broker/queues$"), queue)
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        await page.goto(f"{served}/console/#agents-live")
        view = page.locator(".win[data-win='team'] [data-view='agents-live']")
        card = view.locator(".ag-dispatcher")
        await expect(card.get_by_text("Server_Dispatcher")).to_be_visible()
        await expect(card.get_by_text("Запись карточки подтверждена")).to_be_visible()
        await expect(card.get_by_text("90% за 60 с (9 из 10)")).to_be_visible()
        await expect(card.get_by_text("model-from-result", exact=False)).to_be_visible()
        await expect(card.get_by_text("codex · configured-primary")).to_be_visible()
        await expect(card.get_by_text("gemini · configured-fallback · free")).to_be_visible()
        assert await card.get_by_text("inactive-provider").count() == 0
        assert await page.locator(".win[data-win='team']").count() == 1
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        state.update(alive=False, room_status=None)
        await page.reload()
        await expect(card.get_by_text("Пульс не подтверждён", exact=False)).to_be_visible()
        assert await card.get_by_text("Запись карточки подтверждена").count() == 0
        state.update(runtime_error="queue_inactive")
        await page.reload()
        await expect(card.get_by_text("У очереди нет активной версии")).to_be_visible()
    finally:
        await context.close()
