"""Переходы схемы проверяем в реальном окне и в узкой панели Пульта."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_route_map(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    try:
        help_button = page.get_by_role("button", name="Справка", exact=True)
        await help_button.click()
        guide = page.locator(".route-map")
        await expect(guide).to_be_visible()
        await browser.shot(page, f"routes-{width}")
        if width == 1280:
            await page.locator(".inspector[open] .expand-detail").click()
            await browser.shot(page, "routes-wide")
        stops = guide.locator("summary")
        await expect(stops).to_have_count(14)
        pick = guide.get_by_role("combobox")
        await expect(pick.locator("option")).to_have_count(9)
        for index in range(9):
            await pick.select_option(index=index)
            assert await stops.count() >= 2
            for stop in await stops.all():
                await stop.press("Enter")
                await expect(stop.locator("+ p")).to_be_visible()
                assert await guide.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                await stop.press("Enter")
        await expect(guide).to_contain_text("Напутствие PM")
        await expect(guide).to_contain_text("Новая задача")
        await pick.focus()
        await browser.shot(page, f"visit-{width}")
        await page.locator(".desk-guide summary").click()
        await expect(page.locator(".desk-guide p").first).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(guide).to_have_count(0)
        for label, key in [("Коннекторы", "connectors"), ("Входящие", "inbox"), ("Задачи", "tasks")]:
            await help_button.click()
            await guide.get_by_role("button", name=label).click()
            await page.wait_for_url(f"**/#{key}")
            await expect(guide).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
