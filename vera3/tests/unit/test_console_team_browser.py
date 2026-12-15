"""Единый список агентов, схема связей и паспорта в настоящем браузере."""
import re

import pytest
import test_console_browser as browser
from test_console_browser import ATLAS, STUDIO, WIDTHS, open_console, shot, window
from vera_shared.room import messages, tasks

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_directory_map_and_passports(served, chromium, monkeypatch, width):
    monkeypatch.setitem(WIDTHS, width, 840)
    await tasks.claim(room="main", task_id="agent-page", title="Проверка результата",
                      agent="dot", session="Acer_Office", lease_seconds=600)
    await tasks.update(room="main", task_id="agent-page", agent="dot",
                       fencing_token=1, responsible="Acer_Office")
    await messages.post_message(room="main", message_id="cloud", from_agent="dot",
                                from_session="Remote_Cloud", body="не для паспорта")
    page, problems = await open_console(chromium, served, width, "#executors")
    page.set_default_timeout(5500)
    team = window(page, "team")
    content = team.locator(".content")
    panel = team.locator(".inspector")
    await content.get_by_role("heading", name="Участники").wait_for()
    assert page.url.endswith("#people")
    assert await page.locator("[data-section=executors]").count() == 0
    search = content.get_by_role("searchbox", name="Поиск агентов")
    await search.fill("Проверка результата")
    await content.locator("[data-session=Acer_Office]").click()
    await panel.get_by_text("Паспорт сессии").wait_for()
    assert await panel.get_by_text("Проверка результата", exact=True).count() == 1
    assert "Acer · по имени сессии" in await panel.inner_text()
    assert await panel.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-agent-passport")
    await page.keyboard.press("Escape")
    await search.fill("Remote_Cloud")
    await content.locator("[data-session=Remote_Cloud]").click()
    assert "Облако · по имени сессии" in await panel.inner_text()
    assert "не для паспорта" not in await panel.inner_text()
    await page.keyboard.press("Escape")
    await search.fill("codex-sub")
    await content.locator("[data-profile=atlas]").click()
    await panel.get_by_text("Паспорт агента").wait_for()
    assert "codex-sub/test" in await panel.inner_text()
    await page.keyboard.press("Escape")

    child = {**ATLAS, "agent_def_id": "junior", "name": "Редактор",
             "policy": {**ATLAS["policy"], "lead": "atlas", "role": "Автор"}}
    data = {**STUDIO["team"], "agents": [child, ATLAS]}
    await page.route(re.compile("/api/studio/team$"), lambda route: route.fulfill(json=data))
    await page.goto(f"{served}/console/?map=1#department")
    await content.locator("li:has(> [data-profile=atlas]) > ul [data-profile=junior]").wait_for()
    assert await content.locator("[data-profile=junior]").count() == 1
    for session in ("Acer_Office", "Remote_Cloud"):
        assert await content.locator(f"[data-agent=dot][data-session={session}]").count() == 1
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-agent-map")
    await content.locator("[data-profile=junior]").click()
    await panel.locator(".ag-facts").get_by_text("Атлас").wait_for()
    assert problems == []


@pytest.mark.asyncio
async def test_desktop_opens_passport_with_lazy_assets(served, chromium):
    await messages.post_message(room="main", message_id="online", from_agent="dot",
                                from_session="Desktop_Acer", body="тест")
    page, problems = await open_console(chromium, served, 375)
    page.set_default_timeout(5500)
    session = page.locator("#launcher .present").get_by_text("Desktop_Acer")
    await session.wait_for()
    assert not await page.locator('link[href$="/agents.css"]').count()
    await session.click()
    panel = window(page, "team").locator(".inspector")
    await panel.get_by_text("Паспорт сессии").wait_for()
    await panel.locator(".ag-facts").get_by_text("Desktop_Acer", exact=True).wait_for()
    await page.wait_for_function("getComputedStyle(document.querySelector('.ag-facts')).display === 'grid'")
    assert page.url.endswith("#people")
    await page.keyboard.press("Escape")
    await window(page, "team").locator('[data-session="Desktop_Acer"]').wait_for()
    assert problems == []
