"""Размер действий на сенсорных экранах Пульта."""
from __future__ import annotations

import re

import pytest
from test_console_agent_access_browser import Inner
from test_console_browser import (  # noqa: F401
    chromium,
    console_token,
    open_console,
    served,
    session,
    studio_api,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [320, 768])
async def test_touch_controls_in_sections(served, chromium, width):  # noqa: F811
    context = await chromium.new_context(viewport={"width": width, "height": 820}, has_touch=True, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), studio_api)
    await context.route("**/console/api/agents/connectors", Inner().answer)
    page = await context.new_page()
    page.set_default_timeout(10000)
    await page.goto(f"{served}/console/#usage")
    for key, selector in [
        ("usage", ".bm-caption button"),
        ("pool", ".bp-filters label:has(input[type=checkbox]), .bp-link"),
        ("access", '.aa-embedded [role="switch"]'),
        ("connectors", ".cn-page :is(.cn-open, .toolbar button)"),
        ("office-journal", ".jr-card a"),
        ("vera-connect", "a[href$='/telegram/start']"),
    ]:
        await page.evaluate("key => { location.hash = key }", key)
        target = page.locator(selector).filter(visible=True)
        await target.first.wait_for()
        heights = await target.evaluate_all("els => els.map(el => el.offsetHeight)")
        assert heights and min(heights) >= 44, (key, heights)
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), key
    await context.close()


async def test_escape_hides_a_hovered_chart_before_leaving_the_page(served, chromium):  # noqa: F811
    page, problems = await open_console(chromium, served, 1280, "#sla")
    point = page.locator(".chart .hit").first
    await point.hover()
    tip = page.locator("body > .tip[role=tooltip]")
    await tip.wait_for()
    await page.keyboard.press("Escape")
    assert not await tip.is_visible()
    assert await point.is_visible()
    assert page.url.endswith("#sla")
    assert not problems
