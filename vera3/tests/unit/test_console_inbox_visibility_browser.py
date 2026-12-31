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
