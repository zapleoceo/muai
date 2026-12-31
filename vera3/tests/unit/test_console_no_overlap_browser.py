"""Фоновые чтения стола одного вида не идут одновременно: пока ответа нет, события потока ждут его."""
from __future__ import annotations

import asyncio
import re
from collections import Counter

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session
from test_console_live_store_browser import PROBES

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

BACKGROUND = re.compile(r"/console/api/(desktop/questions|desktop/attention|activity|overview|sla|queue/changes)(\?|$)")
WATCHED = ("desktop/questions", "activity", "queue/changes")
EVENT = "cursor => emit('change', {topic: 'tasks', cursor: String(cursor)}, cursor)"


async def test_live_events_do_not_start_a_second_read_of_one_kind(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary")
    await browser.view(page, "summary").locator(".ask label").filter(has_text="Выкатить пульт").wait_for()
    await page.locator(".vo-office [data-vo-control=events]").click()
    cursor = await page.evaluate("""async () => {
      const {store} = await import(new URL('store.js', document.querySelector('script[type=module]').src));
      return (await store.current('tasks')).cursor;
    }""")
    await page.evaluate("cursor => emit('hello', {topics: {tasks: String(cursor)}}, cursor)", cursor)
    await page.wait_for_load_state("networkidle")
    running, most, total, release = Counter(), Counter(), Counter(), asyncio.Event()

    async def held(route):
        kind = BACKGROUND.search(route.request.url)[1]
        running[kind] += 1
        total[kind] += 1
        most[kind] = max(most[kind], running[kind])
        await release.wait()
        reply = await route.fetch()
        running[kind] -= 1
        await route.fulfill(response=reply)

    await context.route(BACKGROUND, held)
    try:
        # Each event comes after the previous burst has settled (350 ms), so each one asks to read again.
        for step in (1, 2, 3):
            await page.evaluate(EVENT, cursor + step)
            await asyncio.sleep(0.7)
        assert [total[kind] for kind in WATCHED] == [1, 1, 1]
        assert set(most.values()) == {1}
    finally:
        release.set()
    # The events that came during the read are not lost: one more read follows it, not one per event.
    async with asyncio.timeout(15):
        while any(running.values()) or min(total[kind] for kind in WATCHED) < 2:
            await asyncio.sleep(0.05)
    await asyncio.sleep(0.7)
    await page.unroute_all(behavior="wait")
    await context.close()
    assert [total[kind] for kind in WATCHED] == [2, 2, 2]
    assert set(most.values()) == {1}
