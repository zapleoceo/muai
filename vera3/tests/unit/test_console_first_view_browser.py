"""Первое открытие стола: чтения ниже сцены начинаются после видимых и не ждут их бесконечно."""
from __future__ import annotations

import asyncio

import pytest
from test_console_live_store_browser import chromium, new_page, served  # noqa: F401

pytestmark = pytest.mark.asyncio
LATER = {"desktop/gantt", "sla", "finance/financier", "agents/activity"}


@pytest.mark.parametrize("answers", [True, False])
async def test_the_scene_is_read_before_what_lies_below_it(served, chromium, answers):  # noqa: F811
    context, page, _ = await new_page(chromium, served, 1280)
    await page.clock.install()
    asked: set[str] = set()
    page.on("request", lambda r: asked.add(r.url.split("/api/")[1].split("?")[0]) if "/api/" in r.url else None)
    release = asyncio.Event()

    async def held(route):
        await release.wait()
        await route.continue_()

    await page.route("**/api/agents", held)
    async with page.expect_response("**/api/overview"), page.expect_response("**/api/queue/board*"):
        await page.goto(f"{served}/console/")
    await page.clock.run_for(1_000)
    assert "agents" in asked
    assert not asked & LATER

    async with page.expect_request("**/api/sla?days=1"), page.expect_request("**/api/desktop/gantt*"):
        if answers:
            release.set()
        else:
            await page.clock.run_for(2_500)
    await page.wait_for_timeout(0)
    async with asyncio.timeout(10):
        while LATER - asked:
            await page.clock.run_for(50)
    release.set()
    await context.close()
