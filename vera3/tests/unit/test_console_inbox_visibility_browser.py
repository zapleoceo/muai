"""Скрытые входящие не перечитываются на каждый сигнал. При возврате видна последняя версия."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from test_console_live_store_browser import inbox_rows, new_page
from test_inbox_feed_browser import row

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_hidden_inbox_reads_only_on_return(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    calls = []
    version = 1

    async def serve(route):
        feed = "/inbox/feed" in route.request.url
        calls.append("feed" if feed else "inbox")
        body = {"items": [row(version)]} if feed else {
            "sources": [], "items": inbox_rows(f"Версия {version}"), "counts": {}, "next": None,
            "automation": {"enabled": True, "detail": "Приём включён"}}
        await route.fulfill(json={**body, "etag": str(version)})

    await context.route(re.compile(r"/console/api/inbox(?:/feed)?(?:\?|$)"), serve)
    await page.goto(f"{served}/console/")
    await page.locator(".vo-scene [data-vo-station=in]").click()
    await page.locator('.feed-row[data-key="1"]').wait_for(state="attached")
    await page.evaluate("location.hash = 'inbox'")
    await page.get_by_text("Версия 1", exact=True).first.wait_for()
    controls = page.locator(".win.front .window-controls")
    if width == 1280:
        await controls.get_by_label("Развернуть").click()
    await page.evaluate("location.hash = 'tasks'")
    await page.locator('[data-view="tasks"]').wait_for()
    await page.wait_for_load_state("networkidle")
    calls.clear()
    signal = """async v => {
      const {store} = await import(new URL('store.js', document.querySelector('script[type=module]').src));
      await store.topic('inbox', String(v));
    }"""
    for version in (2, 3):
        await page.evaluate(signal, version)
    assert calls == []
    await page.evaluate("location.hash = 'inbox'")
    await page.get_by_text("Версия 3", exact=True).first.wait_for()
    assert calls == ["inbox"]
    await controls.get_by_label("Свернуть").click()
    await page.locator('.feed-row[data-key="3"]').wait_for(state="attached")
    version = 4
    await page.evaluate(signal, version)
    assert calls == ["inbox", "feed", "feed"]
    await page.locator('#dock [data-id="office"]').click()
    await page.get_by_text("Версия 4", exact=True).first.wait_for()
    assert calls[-1] == "inbox"
    if width == 1280:
        await controls.get_by_label("Восстановить размер").click()
        calls.clear()
        version = 5
        await page.evaluate(signal, version)
        assert sorted(calls) == ["feed", "inbox"]
    await controls.get_by_label("Закрыть").click()
    calls.clear()
    version = 6
    await page.evaluate(signal, version)
    await page.locator('.feed-row[data-key="6"]').wait_for(state="attached")
    assert calls == ["feed"]
    assert not problems
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_one_panel_reads_only_the_open_list_and_opens_the_event_task(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    calls = []

    async def activity(route):
        calls.append("events")
        await route.fulfill(json={"generated_at": "2026-12-31T03:00:00", "items": [
            {"id": 42, "at": "2026-12-31T02:59:00", "kind": "progress", "label": "Ход работы", "room": "main",
             "task_id": "T-held", "title": "Разобрать заявку", "text": "Проверили документы", "agent": "claude"}]})

    async def arrivals(route):
        calls.append("inbox")
        await route.fulfill(json={"items": [row(1)], "etag": "1"})

    await context.route("**/console/api/activity", activity)
    await context.route("**/console/api/inbox/feed?*", arrivals)
    await page.goto(f"{served}/console/")
    await page.wait_for_load_state("networkidle")
    office = page.locator("#launcher .vo-office")
    panel = office.locator("#vo-dept-detail")
    events = office.locator("[data-vo-control=events]")
    await office.locator(".vo-scene [data-vo-station=in]").click()
    await panel.locator(".feed-row").wait_for()
    assert calls == ["inbox"]
    await events.click()
    await panel.get_by_text("Проверили документы").wait_for()
    assert await events.get_attribute("aria-expanded") == "true"
    assert not await page.locator(".vo-arrivals").count()
    assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    await page.keyboard.press("Escape")
    assert await events.evaluate("el => document.activeElement === el")
    assert not await panel.is_visible()
    async with page.expect_response("**/api/queue/changes?*"):
        await page.evaluate("emit('change', {topic:'tasks', cursor:'201'}, 201)")
    await page.wait_for_load_state("networkidle")
    assert calls == ["inbox", "events"]
    await events.click()
    await panel.get_by_role("searchbox").fill("T-held")
    await browser.shot(page, f"{width}-events")
    await panel.locator(".vo-card").click()
    await page.locator("[data-card='task:main:T-held']").wait_for()
    await page.evaluate("location.hash='summary'")
    await browser.window(page, "office").wait_for(state="hidden")
    await panel.locator("[data-vo-dept-window=events]").click()
    await browser.view(page, "office-journal").wait_for()
    assert page.url.endswith("#office-journal")
    assert not problems
    await context.close()
