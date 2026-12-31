"""The owner sees a newer code template, compares the texts, chooses and undoes. Real storage, no model calls."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.db.engine import get_session
from vera_shared.llm import agent_registry

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_choice_in_the_role_panel(served, chromium, width, monkeypatch):
    before = agent_registry.TEMPLATES["translate"]
    await agent_registry.save_prompt("translate", before + "\nСохраняй обращение на «вы».", 0)
    monkeypatch.setitem(agent_registry.TEMPLATES, "translate", before + "\nЕдиницы измерения не пересчитывай.")
    async with get_session() as db:
        db.add(agent_registry.Document(kind=agent_registry.KIND, id="dispatcher",
                                       body={"version": 1, "prompt": "Своя цель диспетчера"}))
    page, errors = await browser.open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='agents-live'")
        graph = page.locator(".am-shell")
        panel = graph.locator(".am-panel")
        await graph.locator(".ag-directory").get_by_role("button", name="Переводчик", exact=True).click()
        await expect(panel.get_by_text("В коде новая версия", exact=True)).to_be_visible()
        await browser.shot(page, f"{width}-prompt-drift-notice")
        await panel.get_by_role("button", name="Показать разницу").click()
        card = page.locator(".inspector[open]")
        await expect(card.get_by_role("combobox", name="Сравнение")).to_have_value("code")
        diff = card.locator(".pp-changed")
        await expect(diff.filter(has_text="Единицы измерения")).to_have_count(1)
        await expect(card).not_to_contain_text("Сохраняй обращение")
        await card.get_by_role("combobox", name="Сравнение").select_option("mine")
        await expect(card).to_contain_text("Сохраняй обращение")
        await browser.shot(page, f"{width}-prompt-drift-compare")
        assert await browser.no_sideways_scroll(page)
        await page.evaluate("document.body.classList.toggle('dark')")
        await browser.shot(page, f"{width}-prompt-drift-compare-other-theme")
        await page.evaluate("document.body.classList.toggle('dark')")
        await card.get_by_role("button", name="Взять новую").click()
        field = panel.get_by_label("Промпт агента")
        await expect(panel.get_by_text("В коде новая версия", exact=True)).to_have_count(0)
        assert "Единицы измерения" in await field.input_value()
        await panel.get_by_role("button", name="Вернуть прежний текст").click()
        await expect(panel.get_by_text("В коде новая версия", exact=True)).to_be_visible()
        assert "Сохраняй обращение" in await field.input_value()
        await panel.get_by_role("button", name="Показать разницу").click()
        await card.get_by_role("button", name="Оставить свою").click()
        await expect(panel.get_by_text("В коде новая версия", exact=True)).to_have_count(0)
        assert "Сохраняй обращение" in await field.input_value()

        if await panel.locator(".am-return").is_visible():
            await panel.locator(".am-return").click()
        await graph.locator(".ag-directory").get_by_role("button", name="Секретарь", exact=True).click()
        await panel.get_by_label("Инструмент", exact=True).select_option("dispatcher")
        await expect(panel.get_by_text("Неизвестно, от какой версии правили этот текст.")).to_be_visible()
        await panel.get_by_role("button", name="Правила в коде").click()
        await card.get_by_text("Что есть у диспетчера", exact=True).click()
        await expect(card).to_contain_text("У тебя есть")
        await expect(card.locator("textarea,input")).to_have_count(0)
        await browser.shot(page, f"{width}-prompt-code-rules")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
