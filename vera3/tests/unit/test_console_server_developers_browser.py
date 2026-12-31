"""Владелец меняет модели и число карточек на странице разработчика, черновик переживает опрос."""
from unittest.mock import AsyncMock

import pytest
import test_console_browser as browser
from dashboard.console import broker_models, broker_resources
from playwright.async_api import expect
from test_console_server_developers import ACCOUNTS, PAGE
from vera_shared.llm.templates_executor import RULES

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_models_and_count_are_saved_from_the_studio(served, chromium, width, monkeypatch):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS",
                       "broker-codex=codex:gpt-6.1-sol@owner/3,broker-claude=claude:claude-sonnet-5-5@claude-2")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "aibroker")
    monkeypatch.setattr(broker_models, "broker_model_list", AsyncMock(return_value=PAGE))
    monkeypatch.setattr(broker_resources, "subscriptions", AsyncMock(return_value=ACCOUNTS))
    page, errors = await browser.open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='agents-live'")
        await page.locator(".ag-directory .ag-found[data-role=developer]").click()
        panel = page.get_by_role("region", name="Серверные разработчики")
        codex = panel.locator('[data-principal="broker-codex"]')
        claude = panel.locator('[data-principal="broker-claude"]')
        await expect(codex.get_by_role("group", name="Доступные модели").get_by_role("checkbox")).to_have_count(5)
        for name, why in (("gpt-gone", "подписка сейчас не отдаёт"), ("gpt-off", "выключена в Брокере")):
            await expect(codex.get_by_role("checkbox", name=name)).to_be_disabled()
            await expect(codex.locator("label", has_text=name)).to_contain_text(why)
        await expect(claude.get_by_text("Брокер такую модель не знает")).to_be_visible()
        await expect(codex.locator(".sd-group summary")).to_have_text([
            "Claude по подписке · CLAUDE_A · claude-2 · 1", "Claude по подписке · CLAUDE_A · owner · 1",
            "gemini · по API · 1", "openrouter · по API · 1"])
        for index, why in ((0, "работает по другой подписке"), (2, "только по API, за деньги"), (3, "только по API")):
            group = codex.locator(".sd-group").nth(index)
            await group.locator("summary").click()
            await expect(group.locator("li small, li .sub").first).to_have_text(" · " + why)
        await browser.shot(page, f"server-developer-models-{width}")
        save = codex.get_by_role("button", name="Сохранить")
        await expect(save).to_be_disabled()
        await codex.get_by_role("checkbox", name="gpt-6.1-sol").uncheck()
        await expect(codex.get_by_role("combobox", name="Основная модель")).to_have_value("gpt-6.2-astra")
        count = codex.get_by_label("Сколько карточек сразу")
        wall = codex.get_by_label("Сколько минут может идти прогон")
        await expect(wall).to_have_value("180")
        idle = codex.get_by_label("Через сколько минут тишины остановить")
        await expect(idle).to_have_value("180")
        await idle.fill("90")
        await wall.fill("90")
        effort = codex.get_by_label("Глубина размышления")
        await effort.select_option(label="Высокая")
        await codex.get_by_role("checkbox", name="aibroker").uncheck()
        await count.fill("6")
        await page.evaluate("dispatchEvent(new Event('focus'))")
        await expect(count).to_have_value("6")
        await browser.shot(page, f"server-developers-{width}")
        await save.click()
        await expect(page.locator("#toast")).to_contain_text("Действует со следующего прогона")
        await expect(codex.get_by_role("checkbox", name="gpt-6.1-sol")).not_to_be_checked()
        await expect(count).to_have_value("6")
        await expect(wall).to_have_value("90")
        await expect(effort).to_have_value("high")
        await expect(codex.get_by_role("checkbox", name="aibroker")).not_to_be_checked()
        await codex.get_by_role("checkbox", name="gpt-6.2-astra").uncheck()
        await expect(save).to_be_disabled()
        await expect(codex).to_contain_text("вернёт их в очередь")
        rule = panel.locator('[data-rule="executor-rules"]')
        await rule.get_by_role("textbox").fill("Свои правила")
        await rule.get_by_role("button", name="Сохранить правила").click()
        await expect(rule).to_contain_text("Версия 1")
        await browser.shot(page, f"server-developer-rules-{width}")
        await panel.get_by_role("button", name="Показать задание целиком").click()
        dialog = page.get_by_text("Карточка здесь примерная", exact=False).locator("..")
        await expect(dialog).to_contain_text("Свои правила")
        await page.keyboard.press("Escape")
        await rule.get_by_role("button", name="Вернуть стандартный текст").click()
        await expect(rule).to_contain_text("Версия 2")
        await expect(rule.get_by_role("textbox")).to_have_value(RULES["executor-rules"][1])
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 2")
        assert not errors
    finally:
        await page.context.close()
