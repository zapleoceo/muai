"""Open the real journal route in the shared Chromium console fixture."""

# ruff: noqa: F811
import pytest
import test_console_browser as browser_support
from test_console_browser import chromium, open_console, served, window  # noqa: F401
from test_console_office_journal import seed_journal


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_journal_view(chromium, served, monkeypatch, width):
    await seed_journal(monkeypatch)
    monkeypatch.setitem(browser_support.WIDTHS, 320, 720)
    page, problems = await open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='office-journal'")
        view = window(page, "office").locator(".oj-page")
        await view.get_by_role("heading", name="Журнал работы").wait_for()
        claim = (
            view.locator("details.oj-entry")
            .filter(has=page.locator('a[href="#task:main:personal-card"]'))
            .filter(has=page.locator("summary").get_by_text("Задача принята", exact=True))
        )
        await claim.locator("summary").click()
        await claim.get_by_role("link", name="Открыть задачу").wait_for()
        assert await claim.get_by_role("link", name="Открыть задачу").get_attribute("href") == "#task:main:personal-card"
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert not await view.get_by_text("do-not-emit-email").count()
        await view.get_by_label("Агент").fill("duet")
        await view.get_by_role("button", name="Показать").click()
        await view.get_by_text("Найдено записей: 1", exact=True).wait_for()
        assert not problems
    finally:
        await page.context.close()
