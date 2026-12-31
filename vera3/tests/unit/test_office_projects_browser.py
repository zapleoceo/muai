"""Edit the real project document without navigating to another window."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.db.models import ProjectMembershipRow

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


@pytest.mark.parametrize("width", [375, 1280])
async def test_chat_memo_is_edited_in_its_project(served, sqlite_db, chromium, width):
    async with sqlite_db() as db:
        for key, label in (("41", "Команда"), ("42", "Отчёты")):
            db.add(ProjectMembershipRow(project="sim", kind="chat", key=key, label=label, source="folder"))
    page, errors = await browser.open_console(chromium, served, width, "#projects")

    async def choose():
        await expect(view.locator(".pr-form")).to_be_visible()
        if await picker.is_visible():
            await picker.select_option("sim")
        else:
            await view.locator('[data-project="sim"]').click()
        await expect(chats).to_be_visible()

    try:
        view = browser.view(page, "projects")
        picker, chats = view.locator(".pr-index select"), view.locator(".pr-chats")
        await choose()
        await chats.get_by_label("Чат", exact=True).select_option("42")
        await chats.get_by_label("Памятка чата").fill("Отчёты сохраняй без задачи.")
        await chats.get_by_role("button", name="Сохранить памятку").click()
        await expect(chats.get_by_role("status")).to_have_text("Сохранено")
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"project-chats-{width}")
        await page.reload()
        await choose()
        await expect(chats.get_by_label("Чат", exact=True)).to_have_value("42")
        await expect(chats.get_by_label("Памятка чата")).to_have_value("Отчёты сохраняй без задачи.")
        await chats.get_by_label("Чат", exact=True).select_option("41")
        await expect(chats.get_by_label("Памятка чата")).to_have_value("")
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
