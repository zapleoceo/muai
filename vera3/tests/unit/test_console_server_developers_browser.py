"""Окно «Разработка»: один список моделей с числом запусков, срок и промт; черновик переживает опрос."""
from unittest.mock import AsyncMock

import pytest
import test_console_browser as browser
from dashboard.console import broker_models, broker_resources
from playwright.async_api import expect
from test_console_server_developers import ACCOUNTS, PAGE
from vera_shared.llm.templates_executor import RULES
from vera_shared.office.executors.developer_settings import saved_developers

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
        panel = page.get_by_role("region", name="Разработка")
        codex, claude = (panel.get_by_role("group", name=name) for name in ("Codex", "Claude"))
        await expect(codex.locator(".sd-model label")).to_have_text(["gpt-6.1-sol · основная", "gpt-6.2-astra"])
        await expect(claude).to_contain_text("claude-sonnet-5-5 · сейчас недоступна")
        for gone in ("Глубина", "тишины", "Берёт карточки", "gemini", "openrouter", "gpt-off"):
            await expect(panel).not_to_contain_text(gone)
        save = panel.get_by_role("button", name="Сохранить")
        await expect(save).to_be_disabled()
        for dark in (False, True):
            await page.evaluate("on => document.body.classList.toggle('dark', on)", dark)
            await panel.evaluate("el => el.scrollIntoView()")
            await browser.shot(page, f"developer-window-{width}-{'dark' if dark else 'light'}")
        await page.evaluate("document.body.classList.remove('dark')")
        astra = codex.get_by_label("Сколько запусков сразу: gpt-6.2-astra")
        await expect(astra).to_have_value("3")
        await astra.fill("1")
        wall = panel.get_by_label("Срок одного запуска, минут")
        await expect(wall).to_have_value("180")
        await wall.fill("90")
        reserve = panel.get_by_label("Не запускать при остатке меньше, %")
        await expect(reserve).to_have_value("5")
        await reserve.fill("8")
        await codex.get_by_role("checkbox", name="gpt-6.1-sol").uncheck()
        await expect(codex.locator(".sd-model label").nth(1)).to_have_text("gpt-6.2-astra · основная")
        await page.evaluate("dispatchEvent(new Event('focus'))")
        await expect(astra).to_have_value("1")
        await panel.get_by_role("textbox", name="Общие правила").fill("Свои правила")
        await save.click()
        await expect(page.locator("#toast")).to_contain_text("Действует со следующего запуска")
        await expect(save).to_be_disabled()
        await expect(codex.get_by_role("checkbox", name="gpt-6.1-sol")).not_to_be_checked()
        await expect(astra).to_have_value("1")
        await expect(wall).to_have_value("90")
        await expect(reserve).to_have_value("8")
        saved = await saved_developers()
        assert {key: (one.settings.wall_timeout_s, one.version) for key, one in saved.items()} == {
            "broker-codex": (5400, 1), "broker-claude": (5400, 1)}
        assert saved["broker-codex"].settings.model_limits == {"gpt-6.2-astra": 1}
        await codex.get_by_role("checkbox", name="gpt-6.1-sol").check()
        await codex.get_by_role("checkbox", name="gpt-6.2-astra").uncheck()
        await expect(codex).to_contain_text("Без Astra сложные карточки Codex останутся в очереди")
        await expect(save).to_be_enabled()
        await panel.get_by_text("Правила muai", exact=True).click()
        await expect(panel.get_by_role("textbox", name="Правила проекта muai")).to_be_visible()
        await save.scroll_into_view_if_needed()
        await browser.shot(page, f"developer-window-prompt-{width}")
        await panel.get_by_role("button", name="Показать задание целиком").click()
        dialog = page.get_by_text("Карточка здесь примерная", exact=False).locator("..")
        await expect(dialog).to_contain_text("Свои правила")
        await page.keyboard.press("Escape")
        await panel.get_by_role("button", name="Вернуть стандартный текст").click()
        await expect(panel.get_by_role("textbox", name="Общие правила")).to_have_value(RULES["executor-rules"][1])
        await expect(codex.get_by_role("checkbox", name="gpt-6.2-astra")).not_to_be_checked()
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 2")
        assert not errors
    finally:
        await page.context.close()
