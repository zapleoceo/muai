"""F6 в Chromium: разбор операций прямо в общей истории — отборы, поиск и ответ в два нажатия."""
import pytest
import test_console_browser as browser
from dashboard.console.finance import scope
from sqlalchemy import text
from test_finance_feed import ROWS, seed

chromium = browser.chromium
served = browser.served


async def refs():
    return {"mono:k1", "bybit:S"}


async def rows(page, n):
    found = page.locator(".fin-ledger .fin-entry")
    for _ in range(100):
        if await found.count() == n:
            return
        await page.wait_for_timeout(100)
    raise AssertionError(f"ждали {n} строк, видим {await found.count()}")


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_history_filters_search_and_two_tap_review(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        await rows(page, 6)
        assert not await view.get_by_role("button", name="Транзакции").count()
        assert "События Веры: #77" in await history.locator(".fin-entry", has_text="Кафе Луна").inner_text()
        await history.get_by_label("Направление", exact=True).select_option("income")
        await rows(page, 1)
        await history.get_by_label("Направление", exact=True).select_option("")
        search = history.get_by_label("Поиск по операциям", exact=True)
        await search.press_sequentially("луна")
        await rows(page, 1)
        assert await search.evaluate("e => e === document.activeElement && e.value === 'луна'")
        await search.fill("")
        await rows(page, 6)
        await history.get_by_label("Разбор", exact=True).select_option("pending")
        await rows(page, 1)
        await history.get_by_role("button", name="Неизвестные").click()
        await rows(page, 4)
        assert "В журнале" not in await history.inner_text()
        await browser.shot(page, f"fin-history-review-{width}")
        # нажатие 1 — «Разобрать», нажатие 2 — готовый ответ: меняется только эта запись
        await history.locator('[data-key^="explain:feed:2/"]').click()
        await history.get_by_role("button", name="Подписки и сервисы").click()
        await rows(page, 3)
        async with sqlite_db() as s:
            done = (await s.execute(text("SELECT id FROM fin_transactions WHERE explained_by='owner' ORDER BY id"))).scalars().all()
        assert list(done) == [2]
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()
