"""Владелец меняет модели и число карточек на странице разработчика, черновик переживает опрос."""
# ruff: noqa: F811
from unittest.mock import AsyncMock

import pytest
from dashboard.console import broker_models
from playwright.async_api import expect
from test_console_browser import chromium, open_console, served, shot  # noqa: F401
from test_console_server_developers import MODELS
from vera_shared.llm.templates_executor import RULES

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_models_and_count_are_saved_from_the_studio(served, chromium, width, monkeypatch):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS",
                       "broker-codex=codex:gpt-6.1-sol@owner/3,broker-claude=claude:claude-sonnet-5-5@claude-2")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "aibroker")
    monkeypatch.setattr(broker_models, "broker_model_list", AsyncMock(return_value={"models": MODELS, "providers": []}))
    page, errors = await open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='agents-live'")
        await page.locator(".am-shell .am-node[data-role=developer]").click()
        panel = page.get_by_role("region", name="Серверные разработчики")
        codex = panel.locator('[data-principal="broker-codex"]')
        claude = panel.locator('[data-principal="broker-claude"]')
        await expect(codex.get_by_role("group", name="Доступные модели").get_by_role("checkbox")).to_have_count(2)
        await expect(claude.get_by_text("Брокер сейчас не отдаёт")).to_be_visible()
        save = codex.get_by_role("button", name="Сохранить")
        await expect(save).to_be_disabled()
        await codex.get_by_role("checkbox", name="gpt-6.1-sol").uncheck()
        await expect(codex.get_by_role("combobox", name="Основная модель")).to_have_value("gpt-6.2-astra")
        count = codex.get_by_label("Сколько карточек сразу")
        wall = codex.get_by_label("Сколько минут может идти прогон")
        await expect(wall).to_have_value("60")
        await wall.fill("90")
        effort = codex.get_by_label("Глубина размышления")
        await effort.select_option(label="Высокая")
        await codex.get_by_role("checkbox", name="aibroker").uncheck()
        await count.fill("6")
        await page.evaluate("dispatchEvent(new Event('focus'))")
        await expect(count).to_have_value("6")
        await shot(page, f"server-developers-{width}")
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
        await shot(page, f"server-developer-rules-{width}")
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
