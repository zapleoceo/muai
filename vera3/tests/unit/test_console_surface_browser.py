"""Navigation focus, independent segments and touch targets in the real shell."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_surface_controls(served, chromium, width):
    touch = width == 320
    ctx = await chromium.new_context(viewport={"width": width, "height": 800},
                                     has_touch=touch, is_mobile=touch, reduced_motion="reduce")
    try:
        await ctx.add_cookies([{"name": browser.session.CONSOLE_COOKIE,
                                "value": browser.console_token(), "url": served}])
        await ctx.route(re.compile(r"/console/api/studio/"), browser.studio_api)
        page = await ctx.new_page()
        await page.goto(served + "/console/#summary", wait_until="domcontentloaded")
        switch = page.locator(".desk-toolbar .segmented")
        await switch.wait_for()
        assert await switch.evaluate("""group => {
          const [first, second] = group.children;
          return first.getBoundingClientRect().right < second.getBoundingClientRect().left &&
            getComputedStyle(first).backgroundColor !== getComputedStyle(second).backgroundColor &&
            group.scrollWidth <= group.clientWidth;
        }""")
        assert await page.evaluate("""() => ['#dock', '#bar', '.desktop', '.desk-grid'].every(selector => {
          const node = document.querySelector(selector);
          return node.scrollWidth <= node.clientWidth;
        })""")
        if touch:
            assert await switch.locator("button").evaluate_all(
                "buttons => buttons.every(b => b.getBoundingClientRect().height >= 44)")
        await browser.shot(page, f"surface-desktop-{width}")
        await page.evaluate("location.hash='tasks'")
        selected = page.locator(".front aside .item.selected[data-section=tasks]")
        await selected.wait_for()
        await page.keyboard.press("Tab")
        await selected.focus()
        assert await selected.evaluate("""button => {
          const s = getComputedStyle(button);
          return button.matches(':focus-visible') && s.outlineStyle !== 'none' &&
            parseFloat(s.outlineOffset) <= -parseFloat(s.outlineWidth) && s.outlineColor !== s.backgroundColor;
        }""")
        height = await selected.evaluate("e => e.getBoundingClientRect().height")
        assert height >= 44 if touch else 32 <= height < 40
        await browser.shot(page, f"surface-focus-{width}")
    finally:
        await ctx.close()
