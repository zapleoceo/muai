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
    await page.set_viewport_size({"width": 1280, "height": 4000})  # весь стол на экране: невидимое не читается
    await page.clock.install()
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url.split("/api/")[1].split("?")[0]) if "/api/" in r.url else None)
    release = asyncio.Event()

    async def held(route):
        await release.wait()
        await route.continue_()

    await page.route("**/api/agents?desk=true", held)
    async with page.expect_response("**/api/overview?desk=true"), page.expect_response("**/api/queue/board*"):
        await page.goto(f"{served}/console/")
    await page.clock.run_for(1_000)
    assert "agents" in asked
    assert not LATER & set(asked)

    async with page.expect_request("**/api/sla?days=1"), page.expect_request("**/api/desktop/gantt*"):
        if answers:
            release.set()
        else:
            await page.clock.run_for(2_500)
    await page.wait_for_timeout(0)
    async with asyncio.timeout(10):
        while LATER - set(asked):
            await page.clock.run_for(50)
    assert asked.count("overview") == 1  # плитка исполнителей берёт ответ сцены
    release.set()
    await context.close()


async def test_a_full_screen_does_not_take_the_short_answer_of_the_desk(served, chromium):  # noqa: F811
    context, page, _ = await new_page(chromium, served, 1280)
    async with page.expect_response("**/api/overview?desk=true"), page.expect_response("**/api/agents?desk=true"):
        await page.goto(f"{served}/console/")
    async with page.expect_response(lambda r: r.url.endswith("/api/overview")), \
            page.expect_response(lambda r: r.url.endswith("/api/agents")):
        await page.evaluate("location.hash = '#agents-live'")
    await context.close()
