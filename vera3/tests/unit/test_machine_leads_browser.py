"""Владелец видит и меняет дежурного компьютера в Пульте."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_browser import WIDTHS, open_console, shot, window
from vera_shared.db.engine import get_session
from vera_shared.office import machine_leads, personal_keepers

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_owner_changes_the_lead_in_the_team_section(served, chromium, monkeypatch, width):
    monkeypatch.setitem(WIDTHS, width, 840)
    page, problems = await open_console(chromium, served, width, "#department")
    block = window(page, "team").locator(".ag-leads")
    row = block.locator('[data-computer="acer"]')
    field = row.get_by_label("Acer")
    await expect(field).to_have_value(machine_leads.DEFAULTS["acer"])
    await expect(row).to_contain_text("выдачу ведёт серверный PM")
    await field.fill("New-lead")
    await row.get_by_role("button", name="Сохранить").click()
    await expect(page.locator("#toast")).to_contain_text("Дежурный сохранён")
    await expect(field).to_have_value("New-lead")
    async with get_session() as db:
        assert (await machine_leads.assigned(db))["acer"] == "New-lead"
    limit = block.locator("[data-silence]")
    await expect(limit.get_by_label("Молчание, минут")).to_have_value("30")
    await limit.get_by_label("Молчание, минут").fill("45")
    await limit.get_by_role("button", name="Сохранить").click()
    await expect(page.locator("#toast")).to_contain_text("Порог сохранён")
    await expect(limit.get_by_label("Молчание, минут")).to_have_value("45")
    async with get_session() as db:
        assert await machine_leads.silent_minutes(db) == 45
    await limit.scroll_into_view_if_needed()
    assert await page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 2")
    await shot(page, f"{width}-machine-leads")
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_the_agents_screen_holds_the_same_block(served, chromium):
    page, problems = await open_console(chromium, served, 1280, "#agents-live")
    await expect(window(page, "team").locator(".ag-leads form")).to_have_count(6)
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_owner_names_who_runs_personal_cards_beside_the_leads(served, chromium, monkeypatch, width):
    monkeypatch.setitem(WIDTHS, width, 840)
    page, problems = await open_console(chromium, served, width, "#department")
    block = window(page, "team").locator(".ag-leads [data-personal]")
    names = block.locator("[data-keepers]")
    await names.get_by_role("textbox").fill("dot-main, dot-night,")
    await names.get_by_role("button", name="Сохранить").click()
    await expect(page.locator("#toast")).to_contain_text("Список сохранён")
    await expect(names.get_by_role("textbox")).to_have_value("dot-main, dot-night")
    wait = block.locator("[data-personal-wait]")
    await expect(wait.get_by_role("spinbutton")).to_have_value("15")
    await wait.get_by_role("spinbutton").fill("20")
    await wait.get_by_role("button", name="Сохранить").click()
    await expect(page.locator("#toast")).to_contain_text("Срок сохранён")
    async with get_session() as db:
        assert await personal_keepers.sessions(db) == ["dot-main", "dot-night"]
        assert await personal_keepers.wait_minutes(db) == 20
    await wait.scroll_into_view_if_needed()
    assert await page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 2")
    await shot(page, f"{width}-personal-keepers")
    assert not problems
    await page.context.close()
