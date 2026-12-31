"""Временные дежурства не являются настройкой доступа к личным карточкам."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_browser import WIDTHS, open_console, shot, window
from vera_shared.db.engine import get_session
from vera_shared.office import personal_keepers

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_duty_never_uses_an_editable_session_field(served, chromium, monkeypatch, width):
    monkeypatch.setitem(WIDTHS, width, 840)
    page, problems = await open_console(chromium, served, width, "#agents-live")
    try:
        screen = window(page, "team")
        await expect(screen.locator(".ag-directory")).to_be_visible()
        await screen.locator("[data-catalog=access]").click()
        await expect(screen.locator(".ag-keepers [data-personal]")).to_be_visible()
        await expect(screen.locator(".ag-leads, [data-silence], [data-computer], .ag-routes, .or-live")).to_have_count(0)
        assert not await page.evaluate("performance.getEntriesByType('resource').some(e=>e.name.includes('machine-leads'))")
        assert not problems
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
@pytest.mark.parametrize("path", ["#department", "#access"])
async def test_owner_names_who_runs_personal_cards(served, chromium, monkeypatch, width, path):
    monkeypatch.setitem(WIDTHS, width, 840)
    page, problems = await open_console(chromium, served, width, path)
    block = window(page, "team").locator(".ag-keepers [data-personal]")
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
