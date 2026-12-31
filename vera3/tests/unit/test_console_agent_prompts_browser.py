"""Current prompts appear in the existing cards, including on mobile."""
# ruff: noqa: F811
from unittest.mock import AsyncMock

import pytest
from dashboard.console import sniffer
from test_console_agent_prompts import row
from test_console_browser import chromium, open_console, served, window  # noqa: F401
from test_console_dispatcher_passport_browser import pick
from vera_shared.llm import agent_registry


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_registry_preserves_drafts_and_filters_in_existing_agent_cards(served, chromium, width, monkeypatch):
    from playwright.async_api import expect

    current = row(name="Финансист")
    source = AsyncMock(return_value=[current, row(id="dispatcher"), row(id="otk", name="Проверка")])
    monkeypatch.setattr(agent_registry, "list_agents", source)
    update = AsyncMock(return_value=row(version=4, prompt="Fix {item}"))
    monkeypatch.setattr(agent_registry, "save_prompt", update)
    remote = AsyncMock(return_value={"items": [row(id="sniffer", queue=None, name="Sniffer")]})
    monkeypatch.setattr(sniffer, "_call", remote)
    page, _ = await open_console(chromium, served, width)
    try:
        # This fixture describes the legacy registry without employee roles.
        await page.route("**/console/api/agents/roles", lambda route: route.fulfill(json={"items": []}))
        await page.evaluate("location.hash='agents-live'")
        view = window(page, "team").locator("[data-view=agents-live]")
        await pick(view, node='["service","sniffer"]')
        section = view.locator(".am-panel")
        controls = section.locator('[data-key="prompt-controls"]')
        await expect(controls).to_contain_text("Промпты Брокера · 4")
        await expect(controls).to_be_visible()
        assert await view.locator('[data-key="prompt:vera:dispatcher"]').count() == 1
        assert await section.locator('[data-key="managed:finance"]').count() == 1
        assert await section.locator('[data-key="managed:sniffer"]').count() == 1
        sniffer_card = section.locator('[data-key="managed:sniffer"]')
        await expect(sniffer_card.get_by_label("Промпт агента")).to_be_visible()
        assert not await sniffer_card.get_by_text("При расшифровке речи", exact=False).count()
        card = section.locator('[data-key="managed:finance"]')
        await pick(view, node='["service","finance"]')
        field = card.get_by_label("Промпт агента")
        assert await field.input_value() == current["prompt"]
        await field.fill("Fix {item}")
        scope = controls.get_by_label("Проект агентов")
        await scope.select_option("sniffer")
        await expect(card).to_be_hidden()
        await scope.select_option("vera")
        await expect(field).to_be_visible()
        await expect(field).to_have_value("Fix {item}")
        await card.get_by_text("Сохранить промпт", exact=True).click()
        await card.get_by_text("Версия 4", exact=False).wait_for()
        update.assert_awaited_once_with("finance", "Fix {item}", 3)
        await field.fill("My draft")
        current.update(version=5, prompt="Their edit")
        await controls.get_by_role("button", name="Обновить промпты", exact=True).click()
        assert await card.get_by_label("Ваш черновик").input_value() == "My draft"
        assert await card.get_by_label("Действующая версия").input_value() == "Their edit"
        assert await scope.input_value() == "vera"
        assert await card.get_by_text("Сохранить промпт", exact=True).is_disabled()
        assert await section.evaluate("el=>el.scrollWidth <= el.clientWidth+2")
    finally:
        await page.context.close()
