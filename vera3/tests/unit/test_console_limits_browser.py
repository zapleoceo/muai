"""Long inputs must survive a real console round trip."""
import re

import pytest
import test_console_agent_prompt_browser as prompts
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console import studio_broker
from playwright.async_api import expect
from test_console_controls_browser import new_task

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_long_goal(served, chromium):
    page, sheet, errors = await new_task(chromium, served, 1280)
    try:
        await page.context.unroute(re.compile(r"/console/api/studio/"), browser.studio_api)
        goal = "План " * 5999 + "Финал"
        await sheet.get_by_placeholder("Что нужно сделать?").fill("Проверка цели")
        await sheet.locator("textarea").fill(goal)
        async with page.expect_response("**/api/studio/tasks") as sent:
            await sheet.get_by_role("button", name="Добавить в очередь").click()
        response = await sent.value
        assert response.ok, (await response.text())[:300]
        assert response.request.post_data_json["goal"] == goal
        await sheet.wait_for(state="detached")
        card = page.locator(".inspector[open]").first
        await expect(card).to_be_visible()
        await expect(card).to_contain_text("Финал")
        assert goal in await card.text_content()
        assert not errors
    finally:
        await page.context.close()


async def test_long_agent_prompt(served, chromium, monkeypatch):
    async def models(path, **kwargs):
        assert path == "models"
        return {"data": [prompts.MODEL]}

    monkeypatch.setattr(studio_broker, "request", models)
    async with client(console_app()) as owner:
        response = await owner.post(prompts.AGENT, json={
            "name": "Автор отчётов", "zone": "Отчёты", "model": prompts.MODEL["id"], "active": True,
            "persona": "Собрать выжимку", "expected_version": 0,
        })
        assert response.status_code == 200, response.text
    page = await prompts._settings_page(served, chromium, 1280)
    try:
        await page.locator(".ag-directory").get_by_role("button", name="Автор отчётов", exact=True).click()
        profile = page.locator('.am-panel [data-key="profile:reporter"]')
        await expect(profile).to_have_attribute("open", "")
        await profile.get_by_role("button", name="Изменить агента").click()
        editor = page.get_by_role("dialog", name="Настройки агента", exact=True)
        prompt = "План " * 19999 + "Финал"
        await editor.get_by_label("Промпт агента").fill(prompt)
        await editor.get_by_role("button", name="Сохранить версию").click()
        await expect(editor).to_have_count(0)
        async with client(console_app()) as owner:
            saved = (await owner.get(prompts.AGENT + "/history")).json()
            assert saved[0]["persona"] == prompt
    finally:
        await page.context.close()
