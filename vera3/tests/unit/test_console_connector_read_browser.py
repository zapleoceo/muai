"""The dashboard exposes a separate read action. No external connections."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_source_data_is_text(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    requests = []

    async def answer(route):
        body = route.request.post_data_json
        requests.append({k: v for k, v in body.items() if k != "request_id"})
        await route.fulfill(json={"id": body["request_id"], "at": "2026-12-25T10:00:00.000+00:00",
                                  "state": "done", "task": body["task"], "read_only": True,
                                  "role": "otk", "tool": "otk",
                                  "reason": "Источник · office__issues__read",
                                  "result": "Готово <img src=bad>"})

    try:
        await page.route("**/agents/assign", answer)
        await page.evaluate("location.hash='agents-live'")
        await expect(page.locator(".ag-found[data-role]")).to_have_count(10)
        await page.get_by_role("button", name="Поручить задачу", exact=True).click()
        dialog = page.locator(".inspector[open]")
        await dialog.get_by_label("Задача", exact=True).fill("Проверь X-21")
        await dialog.get_by_role("button", name="Прочитать из источника", exact=True).click()
        await expect(dialog.get_by_label("Вопрос", exact=True)).to_have_value("Проверь X-21")
        await dialog.get_by_label("Сотрудник").select_option("otk")
        await dialog.get_by_label("Доступ", exact=True).select_option("otk")
        await dialog.get_by_role("button", name="Прочитать", exact=True).click()
        await expect(dialog).to_contain_text("Готово <img src=bad>")
        await expect(dialog.locator(".role-result p")).to_be_in_viewport()
        await expect(dialog.locator(".role-result img")).to_have_count(0)
        assert requests == [{"role": "otk", "tool": "otk", "read_only": True, "task": "Проверь X-21"}]
        assert await browser.no_sideways_scroll(page)
        assert not errors
        await browser.shot(page, f"connector-read-{width}")
    finally:
        await page.context.close()
