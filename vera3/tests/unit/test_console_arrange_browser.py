# ruff: noqa: F811 - фикстуры браузера берутся из соседнего файла
"""Значки дока и блоки рабочего стола переставляются мышью и долгим касанием, место запоминается."""
from __future__ import annotations

import pytest
from dashboard.console.pages import STATIC_VERSION
from test_console_browser import (  # noqa: F401
    chromium,
    open_console,
    playwright,
    served,
    shot,
)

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
    # отмена и отпускание над тем же значком — не нажатие: раздел не открывается
    x, y = await centre(page.locator(f"#dock [data-id='{after[1]}']"))
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + 12, y, steps=4)
    await page.locator("#dock .lifted").wait_for()
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(100)  # рука отпускает не мгновенно
    await page.mouse.up()
    await page.wait_for_timeout(300)
    assert not await page.locator(".win:visible").count()
    await page.locator("#dock [data-id='finance']").click()
    await page.locator(".win[data-win='finance']").wait_for()
    assert not errors
    await page.context.close()


async def test_desktop_blocks_are_reordered_and_stay(served, chromium, sqlite_db):
    page, errors = await open_console(chromium, served, 1280)
    metrics, inbox, now = page.locator(".desk-metrics"), page.locator(".inbox-feed"), page.locator(".now")
    await inbox.wait_for()
    pair = [".inbox-feed", ".desk-metrics"]
    assert not await page.evaluate(TOP, pair)
    # за текст блока он не тянется: текст выделяется
    empty = inbox.locator(".feed-empty")
    await empty.evaluate("el => el.scrollIntoView({block: 'center'})")
    # Сцена и вопросы над блоком догружаются и сдвигают его: жать можно, когда место перестало меняться. По центру его не закрывает док.
    await playwright.expect(page.locator(".vo-hall:not([aria-busy])")).to_have_count(1, timeout=15000)
    box, before = await empty.bounding_box(), None
    while box != before:
        await page.wait_for_timeout(400)
        await empty.evaluate("el => el.scrollIntoView({block: 'center'})")
        box, before = await empty.bounding_box(), box
    await page.mouse.move(box["x"] + 20, box["y"] + box["height"] / 2)
    await page.mouse.down()
    await page.mouse.move(box["x"] + 200, box["y"] + box["height"] / 2, steps=6)
    assert not await page.locator(".lifted").count()
    await page.mouse.up()
    assert await page.evaluate("getSelection().toString()")
    await page.evaluate("getSelection().removeAllRanges()")
    await inbox.locator("header").scroll_into_view_if_needed()
    await drag(page, inbox.locator("header h2"), metrics, "desk")
    lifted = await page.locator(".desk-grid .lifted").evaluate(
        "e => [getComputedStyle(e).zIndex, getComputedStyle(e).backdropFilter]")
    assert lifted[0] == "20" and "blur" in lifted[1]  # поверх соседей и со стеклом
    async with page.expect_response("**/api/prefs/desk"):
        await page.mouse.up()
    assert await page.evaluate(TOP, pair)
    await page.reload()
    await page.locator(".desk-grid.arranged .inbox-feed.alone").wait_for()
    await page.locator(".desk-grid.arranged .now.alone").wait_for()
    assert await page.evaluate(TOP, pair)
    full = (await metrics.bounding_box())["width"]
    for block in (inbox, now):  # без пары половинный блок занимает всю ширину
        assert abs((await block.bounding_box())["width"] - full) < 2
    await inbox.scroll_into_view_if_needed()
    await shot(page, "desk-filled")
    assert not errors
    await page.context.close()


async def test_keyboard_moves_icons_and_tab_follows_the_screen(served, chromium, sqlite_db):
    page, errors = await open_console(chromium, served, 1280)
    await page.locator("#dock [data-id='vera']").wait_for()
    before = await page.evaluate(DOCK)
    await page.locator(f"#dock [data-id='{before[0]}']").focus()
    async with page.expect_response("**/api/prefs/dock"):
        await page.keyboard.press("Control+Shift+ArrowRight")
    after = [before[1], before[0], *before[2:]]
    assert await page.evaluate(DOCK) == after
    await page.locator(f"#dock [data-id='{after[0]}']").focus()
    seen = [after[0]]
    for _ in after[1:]:
        await page.keyboard.press("Tab")
        seen.append(await page.evaluate("document.activeElement.dataset.id"))
    assert seen == after  # обход как на экране
    header = page.locator(".inbox-feed header")
    await header.focus()
    async with page.expect_response("**/api/prefs/desk"):
        await page.keyboard.press("Control+Shift+ArrowUp")
    await page.locator(".desk-grid.arranged").wait_for()
    assert not errors
    await page.context.close()


async def test_a_late_reading_does_not_undo_a_newer_move(served, chromium, sqlite_db):
    page, errors = await open_console(chromium, served, 1280)
    await page.locator("#dock [data-id='vera']").wait_for()
    await page.wait_for_load_state("networkidle")
    before = await page.evaluate(DOCK)
    held = []

    async def hold(route):
        held.append((route, await route.fetch()))  # ответ снят до перестановки, отдан после

    await page.route("**/api/prefs", hold)
    await page.evaluate(f"import('./static/{STATIC_VERSION}/js/shell/arrange.js').then(m => {{ m.reloadArrangement(); }})")
    while not held:
        await page.wait_for_timeout(50)
    await page.locator(f"#dock [data-id='{before[0]}']").focus()
    async with page.expect_response("**/api/prefs/dock"):
        await page.keyboard.press("Control+Shift+ArrowRight")
    moved = await page.evaluate(DOCK)
    assert moved != before
    route, response = held[0]
    await route.fulfill(response=response)
    await page.wait_for_timeout(300)
    assert await page.evaluate(DOCK) == moved
    assert not errors
    await page.context.close()


async def test_a_failed_reset_is_shown(served, chromium, sqlite_db):
    page, _ = await open_console(chromium, served, 1280)
    await page.locator("#dock [data-id='vera']").wait_for()
    await page.locator("#dock [data-id='vera']").focus()
    async with page.expect_response("**/api/prefs/dock"):
        await page.keyboard.press("Control+Shift+ArrowLeft")
    await page.route("**/api/prefs/dock", lambda route: route.fulfill(status=500, json={"detail": "нет"}))
    await page.evaluate(f"import('./static/{STATIC_VERSION}/js/shell/arrange.js').then(m => m.resetArrangement())")
    await page.locator("#toast").get_by_text("Порядок не сбросился.").wait_for()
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
