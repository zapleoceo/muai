"""U1: один интерфейс — пять приложений в доке, ни одного обращения к `static/studio`, статика без 4xx."""
import pytest
import test_console_browser as browser
from test_console_browser import go, no_sideways_scroll, open_console, window

served = browser.served
chromium = browser.chromium

DOCK = {"office": "Офис", "team": "Агенты", "broker": "Брокер", "finance": "Финансы", "vera": "Вера"}
pytestmark = pytest.mark.asyncio
FIRST = {"office": "inbox", "team": "agents-live", "broker": "usage", "finance": "finance", "vera": "sources"}


@pytest.mark.parametrize("width", [375, 1280])
async def test_five_apps_open_from_the_merged_static_tree(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    seen: list[str] = []
    bad: list[str] = []
    page.on("request", lambda r: seen.append(r.url))
    page.on("response", lambda r: bad.append(r.url) if r.status >= 400 and "/console/static/" in r.url else None)
    await page.locator("#dock [data-id='office']").wait_for()
    assert await page.locator("#dock [data-id]").evaluate_all("els => els.map(e => e.dataset.id)") == list(DOCK)
    for app, section in FIRST.items():
        if app in ("finance", "team"):
            await page.locator(f"#dock [data-id='{app}']").click()
            await page.wait_for_url(f"**/#{section}")
        else:
            await go(page, app, section)
        await window(page, app).locator(".content h1, .content h2").first.wait_for()
    assert await no_sideways_scroll(page)
    assert not [url for url in seen if "static/studio" in url]
    assert bad == []
    assert problems == []


async def test_tab_opened_before_the_move_still_loads_old_module_addresses(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    await page.locator("#dock [data-id='office']").wait_for()
    exports = await page.evaluate(
        "async () => Object.keys(await import('/console/static/studio/ui.js')).includes('h')")
    assert exports
    assert await page.evaluate(
        "async () => typeof (await import('/console/static/studio/broker.js')).brokerView") == "function"
    assert problems == []
