"""F6 в Chromium: разбор операций прямо в общей истории — отборы, поиск и ответ в два нажатия."""
import pytest
import test_console_browser as browser
from dashboard.console.finance import scope
from financier_support import create_tables
from sqlalchemy import text
from test_finance_auto_rules import DDL, M139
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
    await create_tables()
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        await rows(page, 6)
        assert not await view.get_by_role("button", name="Транзакции").count()
        cafe = history.locator(".fin-entry", has_text="Кафе Луна")
        assert "События Веры" not in await cafe.inner_text()  # служебное скрыто, пока строку не раскрыли
        await cafe.locator("summary").first.click()
        assert "События Веры: #77" in await cafe.inner_text()
        await cafe.locator("summary").first.click()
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


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_owner_undoes_and_narrows_what_his_rule_wrote(served, chromium, sqlite_db, monkeypatch, width):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setenv("FINANCE_EXPLAIN", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    await create_tables()
    async with sqlite_db() as s:
        for statement in (*DDL, *M139):
            if any(f" {name} " in statement for name in ("fin_explanations", "fin_explain_rules", "fin_auto_journal")):
                await s.execute(text(statement))
        await s.execute(text("INSERT INTO fin_explain_rules (id, pattern, explanation, exact, account_id, source_ref, op_type)"
                             " VALUES (5, 'neko', 'Кофе', 1, 1, 'tx:1@a', 'statement')"))
        await s.execute(text("INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, rule)"
                             " VALUES (7, 'explained', 'Кофе', 'owner_rule', 'owner_rule:5'),"
                             " (8, 'explained', 'Кофе', 'owner_rule', 'owner_rule:5'),"
                             " (4, 'explained', 'Проценты', 'code', 'bank:interest')"))
        await s.commit()
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        history = browser.window(page, "finance").locator(".fin-page").get_by_role("region", name="История транзакций")
        await rows(page, 6)

        async def left(n):
            for _ in range(100):
                async with sqlite_db() as s:
                    found = list((await s.execute(text("SELECT tx_id FROM fin_explanations ORDER BY tx_id"))).scalars())
                if len(found) == n:
                    return found
                await page.wait_for_timeout(100)
            raise AssertionError(f"ждали {n} записей, есть {found}")

        entry = history.locator('.fin-entry[data-key="feed:8"]')
        await entry.locator("summary").first.click()
        await browser.shot(page, f"fin-history-owner-rule-{width}")
        await entry.get_by_role("button", name="Отменить", exact=True).click()
        assert await left(2) == [4, 7]
        # операция снова ждёт ответа владельца, у неё прежняя кнопка
        await history.locator('[data-key^="explain:feed:8/"]').first.wait_for(state="attached")
        entry = history.locator('.fin-entry[data-key="feed:7"]')
        await entry.locator("summary").first.click()
        await entry.get_by_role("button", name="Правило только для счёта ответа").click()
        assert await left(1) == [4]  # запись была на другом счёте
        entry = history.locator('.fin-entry[data-key="feed:4"]')
        await entry.locator("summary").first.click()
        assert "решил код" in await entry.inner_text()
        assert await entry.get_by_role("button", name="Отозвать правило").count() == 0
        await entry.get_by_role("button", name="Отменить", exact=True).click()
        assert await left(0) == []
        async with sqlite_db() as s:
            actions = [tuple(r) for r in (await s.execute(text("SELECT tx_id, action FROM fin_auto_journal ORDER BY id"))).all()]
        assert actions == [(8, "undone"), (7, "revoked"), (4, "undone")]
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.close()


@pytest.mark.asyncio
async def test_owner_widens_and_revokes_the_rule(served, chromium, sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setenv("FINANCE_EXPLAIN", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    await create_tables()
    async with sqlite_db() as s:
        for statement in (*DDL, *M139):
            if any(f" {name} " in statement for name in ("fin_explanations", "fin_explain_rules", "fin_auto_journal")):
                await s.execute(text(statement))
        await s.execute(text("INSERT INTO fin_explain_rules (id, pattern, explanation, exact, account_id, source_ref, op_type,"
                             " narrowed) VALUES (5, 'neko', 'Кофе', 1, 1, 'tx:1@a', 'statement', 1)"))
        await s.execute(text("INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, rule)"
                             " VALUES (8, 'explained', 'Кофе', 'owner_rule', 'owner_rule:5')"))
        await s.commit()

    async def rule(page, field, value):
        for _ in range(100):
            async with sqlite_db() as s:
                if (await s.scalar(text(f"SELECT {field} FROM fin_explain_rules"))) == value:
                    return
            await page.wait_for_timeout(100)
        raise AssertionError(field)

    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        entry = page.locator('.fin-entry[data-key="feed:8"]')
        await rows(page, 6)
        await entry.locator("summary").first.click()
        await entry.get_by_role("button", name="Правило для всех своих счетов").click()
        await rule(page, "narrowed", 0)
        await entry.get_by_role("button", name="Правило только для счёта ответа").wait_for()
        await browser.shot(page, "fin-rule-buttons-375")
        assert "Отзыв снимет записей по правилу: 1" in await entry.inner_text()
        buttons = await page.evaluate("""async () => {
          const {autoPanel} = await import('./static/js/views/finance-feed.js');
          const half = (id, pair) => ({id, auto_rule:{id:null, narrowed:true, pair}});
          const count = txs => autoPanel({txs}, () => {}).querySelectorAll('button').length;
          return [count([half(1, 'transfer:1:2'), half(2, 'transfer:1:2')]), count([half(1, null), half(2, null)])];
        }""")
        assert buttons == [1, 2]  # свёрнутый перевод отменяется одной кнопкой
        await entry.get_by_role("button", name="Отозвать правило").click()
        await rule(page, "archived", 1)
        assert await browser.no_sideways_scroll(page) and not errors
    finally:
        await page.close()
