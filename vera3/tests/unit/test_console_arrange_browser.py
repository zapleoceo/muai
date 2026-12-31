# ruff: noqa: F811 - фикстуры браузера берутся из соседнего файла
"""Значки дока переставляются мышью и долгим касанием, место запоминается."""
from __future__ import annotations

import pytest
from dashboard.console.pages import STATIC_VERSION
from test_console_browser import (  # noqa: F401
    chromium,
    open_console,
    served,
    shot,
)

pytestmark = pytest.mark.asyncio
DOCK = "() => [...document.querySelectorAll('#dock > button[data-id]')]" \
       ".sort((a, b) => a.getBoundingClientRect().x - b.getBoundingClientRect().x).map(e => e.dataset.id)"


@pytest.mark.parametrize(("width", "height", "touch"), [(375, 812, True), (768, 1024, False)])
async def test_compact_dock_geometry_and_labels(served, chromium, monkeypatch, width, height, touch):
    from test_console_browser import WIDTHS

    monkeypatch.setitem(WIDTHS, width, height)
    original = chromium.new_context

    async def context(**opts):
        return await original(**opts, has_touch=touch, is_mobile=touch)

    monkeypatch.setattr(chromium, "new_context", context)
    page, errors = await open_console(chromium, served, width, "")
    try:
        dock = page.locator("#dock")
        office = dock.get_by_role("button", name="Офис", exact=True)
        await office.wait_for()
        label = office.locator(".dock-label")
        assert await label.evaluate("el => getComputedStyle(el).opacity") == "0"
        metrics = await dock.evaluate("""el => {
          const css = getComputedStyle(el);
          return [css.padding, css.gap, css.borderRadius,
            [...el.querySelectorAll('button')].map(b => [b.offsetWidth, b.offsetHeight])];
        }""")
        assert metrics[:3] == ["6px 8px", "4px", "22px"]
        assert metrics[3] and all(size == [44, 44] for size in metrics[3])
        if touch:
            await office.tap()
        else:
            await office.hover()
            assert await label.evaluate("el => getComputedStyle(el).opacity") == "1"
            await page.mouse.move(1, 100)
            assert await label.evaluate("el => getComputedStyle(el).opacity") == "0"
            await office.focus()
            await page.keyboard.press("Shift+Tab")
            await page.keyboard.press("Tab")
            assert await office.evaluate("el => el.matches(':focus-visible')")
            assert await label.evaluate("el => getComputedStyle(el).opacity") == "1"
            await page.keyboard.press("Enter")
        await page.locator(".win.front[data-win=office]").wait_for()
        assert await office.get_attribute("aria-pressed") == "true"
        assert await label.evaluate("el => getComputedStyle(el).opacity") == "1"
        assert not errors
    finally:
        await page.context.close()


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


async def test_legacy_desktop_order_cannot_revive_widgets_or_reset_the_dock(served, chromium, sqlite_db):
    page, errors = await open_console(chromium, served, 1280)
    await page.wait_for_load_state("networkidle")
    dock = list(reversed(await page.evaluate(DOCK)))
    saved = {"desk": {"order": ["inbox-feed", "desk-metrics", "now"]}, "dock": {"order": dock}}
    writes = []
    await page.route("**/api/prefs", lambda route: route.fulfill(json={"prefs": saved}))
    page.on("request", lambda r: writes.append(r.url) if "/api/prefs/" in r.url and r.method != "GET" else None)
    await page.reload()
    await page.locator(f"#dock [data-id='{dock[0]}'][style*='order: 1']").wait_for()
    # Виджеты подключаются отдельным модулем после первого показа дока.
    await page.locator(".desk-grid > .desk-metrics").wait_for(state="attached")
    assert await page.evaluate(DOCK) == dock
    assert not await page.locator("#launcher .now, #launcher .inbox-feed, .desk-grid.arranged").count()
    assert await page.locator(".desk-grid > .desk-metrics").count() == 1
    assert await page.locator(".desk-grid > .desk-gantt").count() == 1
    saved["desk"]["order"] = ["server-load", "inbox-feed", "desk-sla", "desk-metrics"]
    await page.reload()
    await page.locator(".desk-grid.arranged").wait_for()
    assert await page.locator(".desk-grid > .server-load").evaluate("el => el.style.order") == "1"
    assert await page.locator(".desk-grid > .desk-sla").evaluate("el => el.style.order") == "2"
    assert await page.locator(".desk-grid > .desk-metrics").evaluate("el => el.style.order") == "3"
    assert not await page.locator("#launcher .now, #launcher .inbox-feed").count()
    assert not writes and not errors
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
