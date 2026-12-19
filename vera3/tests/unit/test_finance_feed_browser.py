"""F6 в Chromium: вкладка «Транзакции» за флагом, фильтры, разбор неизвестной в два нажатия."""
import pytest
import test_console_browser as browser
from dashboard.console.finance import scope
from sqlalchemy import text
from test_finance_feed import ROWS, seed

chromium = browser.chromium
served = browser.served
REFS = {"mono:k1", "bybit:S"}


async def refs():
    return REFS


async def rows(page, n):
    for _ in range(100):
        if await page.locator(".fin-feed-row").count() == n:
            return
        await page.wait_for_timeout(100)
    raise AssertionError(f"ждали {n} строк, видим {await page.locator('.fin-feed-row').count()}")


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_feed_filters_and_two_tap_review(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Транзакции").click()
        feed = view.locator(".fin-feed")
        await feed.locator(".fin-feed-row").first.wait_for()
        assert await feed.locator(".fin-feed-row").count() == 6
        await feed.get_by_label("Знак", exact=True).select_option("in")
        await rows(page, 1)
        await feed.get_by_label("Знак", exact=True).select_option("")
        await feed.get_by_role("button", name="Разбор").click()
        await rows(page, 4)
        await browser.shot(page, f"fin-feed-review-{width}")
        # нажатие 1 — «Разобрать», нажатие 2 — готовый ответ: меняется только эта запись
        neko = lambda: feed.locator(".fin-feed-row", has_text="Neko").first  # noqa: E731
        await neko().get_by_role("button", name="Разобрать").click()
        await feed.get_by_role("button", name="Для всех похожих").wait_for()
        await feed.get_by_role("button", name="Подписки и сервисы").click()
        await rows(page, 3)
        async with sqlite_db() as s:
            done = (await s.execute(text("SELECT id FROM fin_transactions WHERE explained_by='owner' ORDER BY id"))).scalars().all()
        assert list(done) == [2]
        # пакет — отдельный режим с подтверждением и числом записей
        seen = []

        async def accept(dialog):
            seen.append(dialog.message)
            await dialog.accept()
        page.on("dialog", accept)
        await neko().get_by_role("button", name="Разобрать").click()
        await feed.get_by_role("button", name="Для всех похожих (2)").click()
        await feed.get_by_role("button", name="Транспорт").click()
        await rows(page, 1)
        assert seen and "2 операций" in seen[0]
        async with sqlite_db() as s:
            done = (await s.execute(text("SELECT id FROM fin_transactions WHERE explained_by='owner' ORDER BY id"))).scalars().all()
        assert list(done) == [2, 3, 8]
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()
