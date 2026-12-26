"""Source connector read failures leave a usable manual retry."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_source_connector_read_error_and_retry(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280, "#inbox")
    requests = []

    async def read(route):
        requests.append(route.request.method)
        if len(requests) == 1:
            await route.fulfill(status=503, json={"detail": "fixture private error"})
        else:
            await route.continue_()

    try:
        await page.route("**/console/api/connectors", read)
        await browser.go(page, "office", "connectors")
        section = browser.view(page, "connectors")
        await expect(section.locator(".connector-page > .error")).to_have_text(
            "Не удалось проверить подключения. Повторите обновление."
        )
        await expect(section.locator("[data-connector]")).to_have_count(0)
        assert requests == ["GET"]
        await section.get_by_role("button", name="Обновить статус", exact=True).click()
        await expect(section.locator('[data-connector="gmail"]')).to_be_visible()
        await expect(section.locator(".connector-page > .error")).to_have_count(0)
        assert requests == ["GET", "GET"]
        assert all(error.startswith("Failed to load resource:") and "503" in error for error in errors)
    finally:
        await page.context.close()
