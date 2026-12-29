"""«Поручение целиком» in the card shows all of a long brief, not its beginning."""
# ruff: noqa: F811
import pytest
from test_console_browser import chromium, open_console, served  # noqa: F401
from test_full_brief import card, entry
from vera_shared.office.full_brief import HEAD

pytestmark = pytest.mark.asyncio


async def test_the_card_shows_the_whole_brief(served, chromium, sqlite_db):
    await card()
    await entry()
    page, problems = await open_console(chromium, served, 1280, "#task:main:c")
    try:
        service = page.locator("details[data-key=service]").first
        await page.locator("[data-key=details] > summary").click()
        await service.wait_for()
        shown = await service.locator("dt", has_text="Поручение целиком").locator("xpath=following-sibling::dd[1]").text_content()
        assert "открыть экран" in shown and HEAD.strip() not in shown
        assert not problems
    finally:
        await page.context.close()
