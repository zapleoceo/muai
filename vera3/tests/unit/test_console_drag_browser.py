# ruff: noqa: F811 - фикстуры браузера берутся из соседнего файла
"""Перетаскивание окна настоящей мышью: вид окна в движении тот же, что в покое."""
from __future__ import annotations

import pytest
from test_console_browser import chromium, open_console, served, window  # noqa: F401

pytestmark = pytest.mark.asyncio
LOOK = """e => { const s = getComputedStyle(e);
  return [s.backdropFilter, s.backgroundColor, s.opacity, s.boxShadow, s.transform, s.filter, s.borderColor]; }"""


@pytest.mark.parametrize("dark", [True, False])
@pytest.mark.parametrize("handle", ["titlebar", "grip"])
async def test_window_keeps_its_glass_while_moving(served, chromium, sqlite_db, handle, dark):
    page, errors = await open_console(chromium, served, 1280, "#tasks")
    pane = window(page, "office")
    await pane.get_by_role("searchbox", name="Поиск задач").wait_for()
    await page.evaluate("d => document.body.classList.toggle('dark', d)", dark)
    box = await pane.locator("." + handle).bounding_box()
    x = box["x"] + (box["width"] * .7 if handle == "titlebar" else 4)
    y = box["y"] + (20 if handle == "titlebar" else 4)
    await page.mouse.move(x, y)
    rest = await pane.evaluate(LOOK)
    start = await pane.bounding_box()
    assert rest[0] != "none"
    await page.mouse.down()
    for dx, dy in ((-40, -20), (-120, -60), (-200, -100)):
        await page.mouse.move(x + dx, y + dy, steps=4)
        assert await pane.evaluate(LOOK) == rest
    await page.mouse.up()
    assert await pane.evaluate(LOOK) == rest
    assert await pane.bounding_box() != start
    assert not errors
    await page.context.close()


async def test_touch_on_a_phone_leaves_the_window_as_it_was(served, chromium, sqlite_db):
    original = chromium.new_context

    async def touch(**options):
        return await original(**options, has_touch=True, is_mobile=True)

    chromium.new_context = touch
    page, errors = await open_console(chromium, served, 375, "#tasks")
    pane = window(page, "office")
    await pane.get_by_role("searchbox", name="Поиск задач").wait_for()
    box = await pane.locator(".titlebar").bounding_box()
    x, y = box["x"] + box["width"] * .7, box["y"] + 20
    rest, start = await pane.evaluate(LOOK), await pane.bounding_box()
    cdp = await page.context.new_cdp_session(page)
    for kind, dx in (("touchStart", 0), ("touchMove", 40), ("touchMove", 90)):
        await cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": x - dx, "y": y + dx}]})
        assert await pane.evaluate(LOOK) == rest
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    assert await pane.bounding_box() == start
    assert not errors
    await page.context.close()
