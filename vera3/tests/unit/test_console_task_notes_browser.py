"""Owner notes survive a reload on the same card, including multiline text."""
import pytest
from test_console_browser import chromium, open_console, served  # noqa: F401


@pytest.mark.asyncio
async def test_owner_note_in_card_history(served, chromium):  # noqa: F811
    page, problems = await open_console(chromium, served, 375, "#task:main:T-held")
    card = page.locator("[data-card='task:main:T-held']")
    await card.get_by_text("Добавить замечание", exact=True).click()
    text = "Проверить экран\nhttps://example.org/mockup <b>текст</b>"
    await card.get_by_label("Замечание", exact=True).fill(text)
    await card.get_by_role("button", name="Сохранить замечание").click()
    note = card.locator(".story-text").filter(has_text="Проверить экран")
    await note.wait_for()
    await page.reload()
    assert await note.text_content() == text
    assert not await note.locator("b").count()
    assert page.url.endswith("#task:main:T-held")
    assert not problems
