"""Owner notes survive a reload on the same card, including multiline text."""
import pytest
from test_console_browser import (  # noqa: F401
    chromium,
    open_console,
    playwright,
    served,
)


@pytest.mark.asyncio
async def test_owner_note_in_card_history(served, chromium):  # noqa: F811
    page, problems = await open_console(chromium, served, 375, "#task:main:T-held")
    card = page.locator("[data-card='task:main:T-held']")
    await card.get_by_label("Действия с задачей").click()
    await card.get_by_text("Написать", exact=True).click()
    text = "Проверить экран\nhttps://example.org/mockup <b>текст</b>"
    await card.get_by_label("Комментарий", exact=True).fill(text)
    await card.get_by_role("button", name="Отправить").click()
    note = card.locator(".comment-text").filter(has_text="Проверить экран")
    await note.wait_for(state="attached")
    await page.reload()
    assert await note.text_content() == text
    assert not await note.locator("b").count()
    assert page.url.endswith("#task:main:T-held")
    assert not problems


@pytest.mark.asyncio
async def test_owner_note_retries_the_same_client_id_after_a_connection_drop(served, chromium):  # noqa: F811
    """A new UUID for each submit in task-note.js makes the two request bodies differ."""
    page, problems = await open_console(chromium, served, 375, "#task:main:T-held")
    sent = []

    async def interrupt_first_note(route):
        sent.append(route.request.post_data_json)
        if len(sent) == 1:
            await route.abort("failed")
        else:
            await route.continue_()

    try:
        await page.route("**/api/tasks/main/T-held/notes", interrupt_first_note)
        card = page.locator("[data-card='task:main:T-held']")
        await card.get_by_label("Действия с задачей").click()
        await card.get_by_text("Написать", exact=True).click()
        field = card.get_by_label("Комментарий", exact=True)
        submit = card.get_by_role("button", name="Отправить")
        note = "Повтор после обрыва соединения"
        await field.fill(note)
        async with page.expect_response("**/api/tasks/main/T-held"):
            await submit.click()
        await playwright.expect(field).to_have_value(note)
        await playwright.expect(submit).to_be_enabled()
        await playwright.expect(card.locator(".comment-text").filter(has_text=note)).to_have_count(0)

        await submit.click()
        await playwright.expect(card.locator(".comment-text").filter(has_text=note)).to_have_count(1)
        assert len(sent) == 2 and sent[0] == sent[1]
        assert sent[0]["text"] == note and sent[0]["client_id"]
        assert not [problem for problem in problems if "net::ERR_FAILED" not in problem]
    finally:
        await page.context.close()
