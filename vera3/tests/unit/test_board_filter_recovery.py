"""An empty search has a clear message and clearing it restores the current board."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_live_store_browser import new_page, task

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width,total", [(375, 29), (1280, 37), (1280, 0)])
async def test_clear_empty_search_restores_the_board(served, chromium, width, total):
    context, page, errors = await new_page(chromium, served, width)
    states = (["in_progress"] * 11 + ["blocked"] * 25 + ["waiting"] if total == 37
              else ["in_progress"] * 2 + ["blocked"] * 27)[:total]
    stages = {"in_progress": "work", "blocked": "stuck", "waiting": "waiting"}
    items = [task(i, state=state, board_stage=stages[state], title=f"Проверка {i}") for i, state in enumerate(states)]
    await context.route("**/api/queue/board", lambda route: route.fulfill(json={
        "items": items, "cursor": 10, "done_day": {"all": 0}, "completed_count": 0,
    }))
    await context.route("**/api/queue/search?**", lambda route: route.fulfill(json={
        "items": [], "next": None, "total": 0,
    }))
    try:
        await page.goto(f"{served}/console/#tasks")
        view = browser.view(page, "tasks")
        search = view.get_by_role("searchbox", name="Поиск задач")
        cards = view.locator(".kcard")
        footer = view.locator(".ksearch-footer")
        await expect(search).to_be_visible()
        await expect(cards).to_have_count(total)
        await search.fill("Нет такой карточки")
        await expect(footer.get_by_role("status")).to_have_text("Ничего не найдено")
        await expect(cards).to_have_count(0)
        await search.clear()
        await expect(footer).to_be_hidden()
        await expect(cards).to_have_count(total)
        await expect(view.locator("[data-column=work] .kcard")).to_have_count(states.count("in_progress"))
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await context.close()
