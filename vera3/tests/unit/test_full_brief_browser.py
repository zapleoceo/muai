"""«ТЗ» in the card shows all of a long brief, not its beginning."""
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
        brief = page.locator("[data-key=order] details[data-key=brief]").first
        await brief.locator("> summary").click()
        shown = await brief.text_content()
        assert "открыть экран" in shown and HEAD.strip() not in shown
        assert not problems
    finally:
        await page.context.close()
