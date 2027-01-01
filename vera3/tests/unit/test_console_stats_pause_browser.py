"""Плитки и Гант не перечитываются на каждое событие, но событие внутри паузы не теряется."""
from __future__ import annotations

import pytest
from test_console_live_store_browser import chromium, new_page, served  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_events_inside_the_pause_give_one_read_at_its_end(served, chromium):  # noqa: F811
    from playwright.async_api import expect

    context, page, problems = await new_page(chromium, served, 1280)
    await page.set_viewport_size({"width": 1280, "height": 4000})  # весь стол на экране: невидимое не читается
    await page.clock.install()
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url.split("/api/")[1].split("?")[0]) if "/api/" in r.url else None)

    async def settle():
        await page.clock.run_for(400)  # события собираются 350 мс
        await page.wait_for_load_state("networkidle")

    await page.goto(f"{served}/console/")
    await page.locator(".vo-office [data-vo-control=events]").click()
    await expect(page.locator("#launcher [data-vo-department-detail=events] .vo-dept-leases li").first).to_be_visible()
    await page.wait_for_load_state("networkidle")
    assert asked.count("desktop/gantt") == asked.count("sla") == 1

    for cursor in (101, 102, 103):
        before = asked.count("activity")
        async with page.expect_response("**/api/activity"):
            await page.evaluate(f"emit('change', {{topic: 'tasks', cursor: '{cursor}'}}, {cursor})")
            await settle()
        assert asked.count("activity") == before + 1  # лента живая
    assert asked.count("desktop/gantt") == asked.count("sla") == 1

    async with page.expect_response("**/api/desktop/gantt*"):
        await page.clock.run_for(15_000)
    await page.wait_for_load_state("networkidle")
    assert asked.count("desktop/gantt") == asked.count("sla") == 2
    assert problems == []
    await context.close()
