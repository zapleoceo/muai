# ruff: noqa: F811 - фикстуры браузера берутся из соседнего файла
"""Значки дока и блоки рабочего стола переставляются мышью и долгим касанием, место запоминается."""
from __future__ import annotations

import pytest
from test_console_browser import chromium, open_console, served, shot  # noqa: F401

pytestmark = pytest.mark.asyncio
DOCK = "() => [...document.querySelectorAll('#dock > button[data-id]')]" \
       ".sort((a, b) => a.getBoundingClientRect().x - b.getBoundingClientRect().x).map(e => e.dataset.id)"
TOP = "([a, b]) => document.querySelector(a).getBoundingClientRect().top < document.querySelector(b).getBoundingClientRect().top"


async def centre(locator):
    box = await locator.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


async def drag(page, source, target, frames=""):
    x, y = await centre(source)
    tx, ty = await centre(target)
    await page.mouse.move(x, y)
    await page.mouse.down()
    for i, part in enumerate((.35, .7, 1)):
        await page.mouse.move(x + (tx - x) * part, y + (ty - y) * part, steps=6)
        if frames:
            await shot(page, f"{frames}-move{i}")


@pytest.mark.parametrize("width", [1280])
async def test_dock_icons_are_reordered_and_stay(served, chromium, sqlite_db, width):
    page, errors = await open_console(chromium, served, width)
    await page.locator("#dock [data-id='vera']").wait_for()
    before = await page.evaluate(DOCK)
    windows = await page.locator(".win").count()
    first, last = page.locator(f"#dock [data-id='{before[0]}']"), page.locator(f"#dock [data-id='{before[-1]}']")
    await drag(page, first, last, "dock")
    async with page.expect_response("**/api/prefs/dock"):
        await page.mouse.up()
    after = before[1:] + before[:1]
    assert await page.evaluate(DOCK) == after
    assert await page.locator(".win").count() == windows  # отпускание не открывает раздел
    await page.reload()
    await page.locator(f"#dock [data-id='{after[0]}'][style*='order: 1']").wait_for()
    assert await page.evaluate(DOCK) == after
    # Escape возвращает как было, обычное нажатие по-прежнему открывает раздел
    await drag(page, page.locator(f"#dock [data-id='{after[0]}']"), page.locator(f"#dock [data-id='{after[-1]}']"))
    await page.keyboard.press("Escape")
    await page.mouse.up()
    assert await page.evaluate(DOCK) == after
    await page.locator("#dock [data-id='finance']").click()
    await page.locator(".win[data-win='finance']").wait_for()
    assert not errors
    await page.context.close()


async def test_desktop_blocks_are_reordered_and_stay(served, chromium, sqlite_db):
    page, errors = await open_console(chromium, served, 1280)
    metrics, kanban = page.locator(".desk-metrics"), page.locator(".desk-kanban")
    await kanban.wait_for()
    pair = [".desk-metrics", ".desk-kanban"]
    assert await page.evaluate(TOP, pair)
    await kanban.scroll_into_view_if_needed()
    bar = kanban.locator(".desk-toolbar")
    await drag(page, bar, metrics, "desk")
    async with page.expect_response("**/api/prefs/desk"):
        await page.mouse.up()
    assert not await page.evaluate(TOP, pair)
    await page.reload()
    await page.locator(".desk-grid.arranged .desk-kanban").wait_for()
    assert not await page.evaluate(TOP, pair)
    assert not errors
    await page.context.close()


async def test_long_press_reorders_on_a_phone(served, chromium, sqlite_db):
    original = chromium.new_context

    async def touch(**options):
        return await original(**options, has_touch=True, is_mobile=True)

    chromium.new_context = touch
    page, errors = await open_console(chromium, served, 375)
    await page.locator("#dock [data-id='vera']").wait_for()
    before = await page.evaluate(DOCK)
    x, y = await centre(page.locator(f"#dock [data-id='{before[0]}']"))
    tx, ty = await centre(page.locator(f"#dock [data-id='{before[1]}']"))
    cdp = await page.context.new_cdp_session(page)

    async def send(kind, px=None, py=None):
        points = [] if px is None else [{"x": px, "y": py}]
        await cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

    await send("touchStart", x, y)
    await page.locator("#dock .lifted").wait_for()
    await send("touchMove", (x + tx) / 2, ty)
    await send("touchMove", tx, ty)
    async with page.expect_response("**/api/prefs/dock"):
        await send("touchEnd")
    assert await page.evaluate(DOCK) == [before[1], before[0], *before[2:]]
    assert not errors
    await page.context.close()
