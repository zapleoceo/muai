"""Edit the real project document without navigating to another window."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_project_picker_survives_hidden_search(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280, "#projects")
    try:
        view = browser.view(page, "projects")
        picker = view.locator(".pr-index select")
        await expect(view.locator(".pr-form")).to_be_visible()
        current = await picker.input_value()
        count = await picker.locator("option").count()
        assert current and count > 1
        await view.get_by_label("Найти проект").fill("no_such_project_q")
        await expect(view.get_by_text("Проект не найден")).to_be_visible()
        await view.get_by_label("Описание").fill("Проверка черновика")
        await page.set_viewport_size({"width": 375, "height": 740})
        await expect(picker).to_be_visible()
        await expect(picker).to_have_value(current)
        await expect(picker.locator("option")).to_have_count(count)
        await expect(view.get_by_label("Описание")).to_have_value("Проверка черновика")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_projects_editor(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width, "#projects")
    try:
        view = browser.view(page, "projects")
        await expect(view.locator(".pr-form")).to_be_visible()
        picker = view.locator(".pr-index select")
        if await picker.is_visible():
            await picker.select_option("sim")
        else:
            await view.locator('[data-project="sim"]').click()
        await expect(view.locator(".pr-head h2")).to_have_text("SIM")
        await browser.shot(page, f"project-{width}")
        area = view.get_by_label("Тип проекта")
        await expect(area).to_have_value("work")
        await view.get_by_label("Описание").fill("Описание <b>без разметки</b>")
        await view.get_by_label("Промпт правил проекта").fill("Разбирай только сообщения этого проекта.")
        await view.get_by_role("button", name="Сохранить", exact=True).click()
        await expect(view.get_by_role("status")).to_have_text("Сохранено")

        assert await browser.no_sideways_scroll(page)
        assert len(page.context.pages) == 1
        await page.reload()
        await expect(view.locator(".pr-form")).to_be_visible()
        if await picker.is_visible():
            await picker.select_option("sim")
        else:
            await view.locator('[data-project="sim"]').click()
        await expect(view.get_by_label("Описание")).to_have_value("Описание <b>без разметки</b>")
        assert not errors
    finally:
        await page.context.close()
