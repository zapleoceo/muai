"""Desktop modules stay in the same versioned build and restore saved geometry."""
import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console import pages
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

MODULES = {
    "desk": "desktop",
    "desk-bounds": "deskBounds",
    "desk-content": "deskContent",
    "desk-menu": "deskMenu",
    "desk-stack": "deskStack",
    "desk-window": "createWindow",
}


async def test_desk_static_modules_are_preloaded_and_versioned():
    paths = {f"js/shell/{name}.js" for name in MODULES}
    assert paths <= set(pages.start_modules())
    assert pages._fingerprint() == pages.STATIC_VERSION
    async with client(console_app(), signed_in=False) as c:
        for name, symbol in MODULES.items():
            path = f"js/shell/{name}.js"
            current = await c.get(f"/console/static/{pages.STATIC_VERSION}/{path}")
            plain = await c.get(f"/console/static/{path}")
            stale = await c.get(f"/console/static/0123456789ab/{path}")
            assert current.status_code == plain.status_code == 200
            assert current.content == plain.content
            assert current.headers["cache-control"] == "public, max-age=31536000, immutable"
            assert stale.status_code == 404
            assert f"export function {symbol}(" in current.text


async def test_desk_restores_preexisting_layout_on_first_open(served, chromium):
    rect = [80, 60, 740, 480]
    async with client(console_app()) as c:
        saved = await c.put("/console/api/prefs/windows", json={
            "value": {"v": 1, "at": 100, "wins": {"office": {"rect": rect, "max": False}}},
        })
        assert saved.status_code == 200

    page, problems = await browser.open_console(chromium, served, 1280, "#tasks")
    try:
        office = browser.window(page, "office")
        await expect(office).to_be_visible()
        await browser.view(page, "tasks").wait_for()
        assert await office.evaluate("w => ['left','top','width','height'].map(k => parseInt(w.style[k]))") == rect
        exported = await page.evaluate(
            f"async () => Object.keys(await import('/console/static/{pages.STATIC_VERSION}/js/shell/desk.js'))")
        assert exported == ["desktop"]
        await office.locator('[data-action="min"]').click()
        await expect(office).to_be_hidden()
        await page.locator('#dock [data-id="office"]').click()
        await expect(office).to_be_visible()
        assert await office.evaluate("w => ['left','top','width','height'].map(k => parseInt(w.style[k]))") == rect
        assert not problems
    finally:
        await page.context.close()
