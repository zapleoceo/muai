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
async def test_owner_switch_reports_saved_mode_and_keeps_broker_available(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 830})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    state = {**BASE, "owner_control_available": True}
    changes = []

    async def agents(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "dispatcher": state,
                                 "counters": {"unassigned_cards": 0}, "accounts": []})

    async def change(route):
        assert route.request.method == "PUT"
        desired = route.request.post_data_json["mode"]
        changes.append(desired)
        state.update(requested_mode=desired, mode="legacy" if desired == "paused" else "live")
        await route.fulfill(json={"ok": True})

    await context.route(re.compile(r"/console/api/agents$"), agents)
    await context.route(re.compile(r"/console/api/agents/dispatcher-mode$"), change)
    page = await context.new_page()
    try:
        await page.goto(f"{served}/console/#agents-live")
        toggle = page.get_by_role("switch", name="Серверный режим")
        await expect(toggle).to_be_checked()
        await browser.shot(page, "agents-owner-control-live-375")
        await toggle.click()
        await expect(toggle).not_to_be_checked()
        await expect(page.locator(".ag-dispatcher summary").get_by_text("Прежний разбор", exact=True)).to_be_visible()
        resource = page.get_by_role("group", name="Ресурс диспетчера")
        await expect(resource.get_by_role("button", name=re.compile("^Брокер"))).to_be_visible()
        await browser.shot(page, "agents-owner-control-paused-375")
        await toggle.click()
        await expect(toggle).to_be_checked()
        assert changes == ["paused", "live"]
    finally:
        await context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_dispatcher_passport_layout_and_truthful_liveness(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 830}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    state = dict(BASE)

    async def agents(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "dispatcher": state,
                                 "counters": {"alive": 1, "busy": 1, "unassigned_cards": 0}, "accounts": [{
                                     "label": "Исполнительский аккаунт", "provider": "codex", "windows": [],
                                     "sessions": [{"reference": "acer", "label": "Acer Office", "status": "busy",
                                                   "alive": True, "machine": "Acer", "runtime": "Windows",
                                                   "model": "codex-fixture", "cards_in_work": 1}],
                                 }]})

    async def overview(route):
        shared = {"online": True, "state": "busy", "assigned": [], "tasks": [], "done_7d": 0, "agent": "dot"}
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "flow": [], "registrations": [],
                                  "sla_days": [], "executors": [
            {**shared, "session": "Acer_Office", "registration_reference": "acer",
             "tasks": [{"room": "main", "task_id": "synthetic", "title": "Синтетическая проверка"}]},
            {**shared, "session": "Separate_Cloud", "state": "online"},
        ]})

    async def queue(route):
        await route.fulfill(json=[{"name": "agent.office", "active_version": 2, "versions": [
            {"version": 1, "steps": [{"provider": "inactive-provider"}]},
            {"version": 2, "steps": [{"provider": "codex", "model": "configured-primary"},
                                     {"provider": "gemini", "model": "configured-fallback", "tier": "free"}]},
        ]}])

    async def financier(route):
        await route.fulfill(json={"enabled": True, "available": True, "alive": True, "model": "finance-fixture",
                                  "queue": 3, "open_suggestions": 2, "last_daily_at": "2026-12-20T03:19:57"})

    await context.route(re.compile(r"/console/api/agents$"), agents)
    await context.route(re.compile(r"/console/api/overview$"), overview)
    await context.route(re.compile(r"/console/api/studio/broker/queues$"), queue)
    await context.route(re.compile(r"/console/api/finance/financier$"), financier)
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        entry = "team" if width == 1280 else "agents-live"
        await page.goto(f"{served}/console/#{entry}")
        view = page.locator(".win[data-win='team'] [data-view='agents-live']")
        card = view.locator(".ag-dispatcher")
        route_map = view.get_by_role("region", name="Маршрут входящих")
        await expect(view.locator(".ag-counters")).to_contain_text("2 на связи")
        await expect(route_map.get_by_role("button", name=re.compile("^Входящие"))).to_be_visible()
        await expect(route_map.locator(".ag-dispatch").get_by_role("button", name=re.compile("^Брокер"))).to_be_visible()
        await expect(route_map.locator(":scope > :last-child")).to_have_attribute("aria-label", "Исполнители")
        finance_card = route_map.locator('[data-key="financier"]')
        await expect(finance_card.get_by_text("Финансист", exact=True)).to_be_visible()
        await finance_card.locator("summary").click()
        await expect(finance_card.get_by_text("finance-fixture", exact=True)).to_be_visible()
        await expect(finance_card.get_by_role("button", name="Открыть Финансы")).to_be_visible()
        await finance_card.locator("summary").click()
        assert not await page.locator("[data-section=department], [data-section=duties]").count()
        await expect(card.get_by_text("Server_Dispatcher")).to_be_visible()
        await expect(card.get_by_text("Запись карточки подтверждена")).not_to_be_visible()
        await browser.shot(page, f"agents-flow-{width}")
        await card.locator("summary").click()
        await expect(card.get_by_text("Запись карточки подтверждена")).to_be_visible()
        await expect(card.get_by_text("90% за 60 с (9 из 10)")).to_be_visible()
        await expect(card.get_by_text("model-from-result", exact=False)).to_be_visible()
        await expect(card.get_by_text("codex · configured-primary")).to_be_visible()
        await expect(card.get_by_text("gemini · configured-fallback · free")).to_be_visible()
        assert await card.get_by_text("inactive-provider").count() == 0
        acer = route_map.locator('[data-key="acer"]')
        assert await acer.count() == 1
        await expect(route_map.get_by_text("Separate_Cloud", exact=False)).to_be_visible()
        await acer.locator("summary").click()
        await expect(acer.get_by_text("codex-fixture", exact=True)).to_be_visible()
        await expect(acer.get_by_text("Исполнительский аккаунт", exact=False)).to_be_visible()
        await expect(acer.get_by_role("button", name="Синтетическая проверка")).to_be_visible()
        assert await page.locator(".win[data-win='team']").count() == 1
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        state.update(alive=False, room_status=None)
        await page.reload()
        await expect(card.get_by_text("Пульс не подтверждён", exact=False)).to_be_visible()
        assert await card.get_by_text("Запись карточки подтверждена").count() == 0
        state.update(runtime_error="queue_inactive")
        await page.reload()
        await card.locator("summary").click()
        await expect(card.get_by_text("У очереди нет активной версии")).to_be_visible()
    finally:
        await context.close()
