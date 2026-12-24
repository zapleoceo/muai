"""Edit the real project document without navigating to another window."""

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_merge_with_real_api(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280, "#projects")
    page.set_default_timeout(6000)
    view = browser.view(page, "projects")

    def button(title):
        return view.get_by_role("button", name=title, exact=True)

    try:
        for key, label in [("testa", "Первый"), ("testb", "Второй")]:
            await button("Новый проект").click()
            await view.get_by_label("Название").fill(label)
            await view.get_by_label("Ключ проекта").fill(key)
            await view.get_by_label("Тип проекта").select_option("personal")
            await button("Создать").click()
            await expect(view.locator(".pr-head h2")).to_have_text(label)
        await view.get_by_label("Промпт правил проекта").fill("Сохранить правило")
        await button("Сохранить").click()
        await expect(view.get_by_role("status")).to_have_text("Сохранено")
        await button("Удалить проект…").click()
        await view.get_by_label("Передать в проект").select_option("testa")
        await button("Предпросмотр").click()
        await view.get_by_role("checkbox").check()
        await button("Объединить и удалить").click()
        await expect(view.locator(".pr-head h2")).to_have_text("Первый")
        await expect(view.locator('[data-project="testb"]')).to_have_count(0)
        await view.get_by_label("Область промпта").select_option("testb")
        await expect(view.get_by_label("Промпт правил проекта")).to_have_value(
            "Сохранить правило"
        )
        assert not errors
    finally:
        await page.context.close()
