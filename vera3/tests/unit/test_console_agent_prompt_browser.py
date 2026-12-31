"""Owner prompt settings use the real storage and the actual runtime readers."""
from __future__ import annotations

from uuid import uuid4

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console import studio_broker
from playwright.async_api import expect
from test_server_dispatcher_core import item
from vera_shared.inbox.dispatch_core.owner_rules import load_owner_rules
from vera_shared.inbox.dispatch_core.prompt import build_prompt
from vera_shared.inbox.project_rules import load_project_rules

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
AGENT = "/console/api/studio/agents/reporter"
MODEL = {"id": "codex-sub/report", "owned_by": "codex-sub", "billing_type": "subscription",
         "available": True, "capabilities": ["chat:fast"]}
RULES = "/console/api/inbox/rules"


async def _settings_page(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 825}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    page = await context.new_page()
    page.set_default_timeout(8000)
    await page.goto(f"{served}/console/#agents-live")
    return page


@pytest.mark.parametrize("width", [375, 1280])
async def test_dispatcher_prompt_is_discoverable_and_persists_for_the_real_dispatcher(served, chromium, width):
    async with client(console_app()) as owner:
        assert (await owner.put(RULES, json={"text": "Проверять срок в каждом сообщении"})).status_code == 200
        assert (await owner.put(RULES, json={"project": "vera", "text": "Первое правило проекта"})).status_code == 200

    page = await _settings_page(served, chromium, width)
    try:
        if width == 375:
            await page.evaluate("location.hash = 'agents-live:dispatcher'")
        else:
            agents = page.locator(".win[data-win='team']")
            await agents.get_by_role("button", name="Диспетчер", exact=True).click()
        await expect(page.locator(".am-panel").get_by_label("Промпт агента")).to_be_visible()
        await expect(page.locator(".am-panel").get_by_text("Рабочие инструменты", exact=True)).to_be_visible()
        action = page.get_by_role("button", name="Правила диспетчера", exact=True)
        await action.click()
        editor = page.locator(".win[data-win='team'] .inspector[open]")
        await expect(editor.get_by_role("heading", name="Правила диспетчера")).to_be_visible()
        field = editor.get_by_label("Правила диспетчера")
        await expect(field).to_have_value("Проверять срок в каждом сообщении")
        await field.fill("Обращения владельца отмечать приоритетом")
        await editor.get_by_role("button", name="Сохранить правила").click()
        await expect(editor.get_by_text("Сохранено", exact=True)).to_be_visible()

        await editor.get_by_label("Область правил").select_option("vera")
        await expect(field).to_have_value("Первое правило проекта")
        await field.fill("Ссылки на выпуски сохранять в карточке")
        await editor.get_by_role("button", name="Сохранить правила").click()
        await expect(editor.get_by_text("Сохранено", exact=True)).to_be_visible()

        await editor.get_by_role("button", name="Закрыть карточку").click()
        await action.click()
        await expect(field).to_have_value("Обращения владельца отмечать приоритетом")
        await editor.get_by_label("Область правил").select_option("vera")
        await expect(field).to_have_value("Ссылки на выпуски сохранять в карточке")
        await browser.shot(page, f"{width}-dispatcher-prompt")
        assert await browser.no_sideways_scroll(page)

        system = build_prompt(await load_owner_rules(), item(), None, project="vera",
                              project_rules=await load_project_rules("vera")).messages()[0]["content"]
        assert "Обращения владельца отмечать приоритетом" in system
        assert "Ссылки на выпуски сохранять в карточке" in system
        assert "Первое правило проекта" not in system
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_studio_prompt_edit_appears_in_the_profile_and_is_sent_to_broker(served, chromium, monkeypatch, width):
    submitted = []

    async def downstream(path, **kwargs):
        if path == "models":
            return {"data": [MODEL]}
        if path == "jobs" and "post" in kwargs:
            submitted.append(kwargs["post"])
            return {"job_id": 6}
        raise AssertionError(path)

    monkeypatch.setattr(studio_broker, "request", downstream)
    async with client(console_app()) as owner:
        created = await owner.post(AGENT, json={
            "name": "Автор отчётов", "zone": "Отчёты", "model": MODEL["id"], "active": True,
            "persona": "Собрать выжимку", "expected_version": 0,
        })
        assert created.status_code == 200, created.text

    page = await _settings_page(served, chromium, width)
    try:
        await page.locator(".ag-directory").get_by_role("button", name="Автор отчётов", exact=True).click()
        profile = page.locator('[data-key="profile:reporter"]')
        await expect(profile).to_have_attribute("open", "")
        await expect(profile.get_by_text("Зона ответственности: Отчёты\nСобрать выжимку", exact=True)).to_be_visible()
        await profile.get_by_role("button", name="Изменить агента").click()
        editor = page.get_by_role("dialog", name="Настройки агента", exact=True)
        await expect(editor.get_by_label("Имя", exact=True)).to_be_focused()
        await expect(editor.get_by_role("button", name="Развернуть карточку")).to_have_count(0)
        field = editor.get_by_label("Промпт агента")
        await expect(field).to_have_value("Зона ответственности: Отчёты\nСобрать выжимку")
        await expect(editor.locator("textarea")).to_have_count(1)
        await field.fill("Собрать выжимку и перечислить источники")
        await expect(editor.get_by_label("Модель Брокера")).to_have_value(MODEL["id"])
        await expect(editor.get_by_label("Активировать агента")).to_be_checked()
        await browser.shot(page, f"{width}-studio-prompt")
        await editor.get_by_role("button", name="Сохранить версию").click()
        await expect(editor).to_have_count(0)
        await expect(profile.get_by_text("Собрать выжимку и перечислить источники", exact=True)).to_be_visible()
        assert await browser.no_sideways_scroll(page)

        async with client(console_app()) as owner:
            saved = (await owner.get(AGENT + "/history")).json()
            assert saved[0]["persona"] == "Собрать выжимку и перечислить источники"
            assert [definition["version"] for definition in saved] == [2, 1]
            run = await owner.post(AGENT + "/run", json={
                "prompt": "Собери отчёт", "version": 2, "priority": "batch", "request_id": str(uuid4()),
            })
            assert run.json() == {"job_id": 6}, run.text
        assert len(submitted) == 1
        instructions = [m["content"] for m in submitted[0]["messages"] if m["role"] == "system"]
        assert any("Собрать выжимку и перечислить источники" in text for text in instructions)
        assert submitted[0]["labels"]["version"] == "2"
    finally:
        await page.context.close()
