from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.finance import balances, ledger, mono_sync
from dashboard.console.studio_team import state as st
from finance_feed_schema import empty_feed
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

chromium = browser.chromium
served = browser.served


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 768, 1280])
async def test_unified_finance_history_keeps_filters(served, chromium, monkeypatch, width):
    monkeypatch.setitem(browser.WIDTHS, 320, 700)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    now = ledger.today()
    old = now.replace(day=1) - timedelta(days=2)
    for name, currency, value in (("Карта A", "USD", "100"), ("Карта B", "VND", "10000")):
        await balances.save(balances.Snapshot(month=old.isoformat()[:7], currency=currency,
                                              rev=0, account=name, day=old, balance=value))
    for key, account, kind, title in (("older", "Карта A", "expense", "Списано тогда"),
                                        ("newer", "Карта B", "income", "Новое поступление")):
        rec = ledger.Record(rev=0, kind=kind, title=title, amount="9", currency="USD" if key=="older" else "VND",
                            day=old if key=="older" else now, account=account)
        await st.edit(ledger.STORE, key, 0, {**rec.clean(), "source": "Fixture"})
    async with get_session() as db:
        db.add(EventRow(source="gmail", project="personal", account="fixture", source_event_id="unclear",
                        occurred_at=utc_naive_now(), content_text="Transaction 11 USD", triage_status="done"))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view=browser.window(page, "finance").locator(".fin-page")
        history=view.get_by_role("region", name="История транзакций")
        await history.get_by_text("Списано тогда", exact=True).wait_for()
        await history.get_by_text("Уточнить:", exact=False).wait_for()
        navigation = view.get_by_role("navigation", name="Разделы финансов")
        # С пятым разделом меню на телефоне намеренно стоит в два ряда (finance.css).
        assert await navigation.evaluate(
            "n => new Set(Array.from(n.children, c => Math.round(c.getBoundingClientRect().top))).size"
        ) == (1 if width > 375 else 2)
        assert await navigation.evaluate("n => n.scrollWidth <= n.clientWidth + 1")
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        await browser.shot(page, f"finance-start-{width}")
        days = await history.locator(".fin-ledger-day time").evaluate_all("nodes => nodes.map(n => n.dateTime)")
        assert old.isoformat() in days and now.isoformat() in days and days == sorted(set(days), reverse=True)
        assert not await view.evaluate("(root) => [...root.childNodes].some(n=>n.nodeType===3&&/^(false|null|undefined)$/.test(n.textContent.trim()))")
        # График остатков стоит выше фильтров: на низком окне до них доходят прокруткой окна.
        direction = view.get_by_label("Направление", exact=True)
        await direction.scroll_into_view_if_needed()
        filters = await direction.bounding_box()
        window = await browser.window(page, "finance").bounding_box()
        assert filters and window and filters["y"] + filters["height"] <= window["y"] + window["height"] + 1  # прокрутка округляет до пикселя
        await browser.shot(page, f"synthetic-finance-history-{width}")
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await history.get_by_text("Уточнить:", exact=False).wait_for()
        assert not await history.get_by_text("Списано тогда", exact=True).is_visible()
        await browser.shot(page, f"synthetic-finance-unresolved-{width}")
        candidate = history.locator(".fin-entry").filter(has_text="Уточнить")
        assert "направление" in await candidate.inner_text()
        assert "счёт" in await candidate.inner_text()
        await candidate.get_by_role("button", name="Подтвердить или исправить", exact=True).click()
        await view.get_by_label("Тип", exact=True).select_option("expense")
        await view.get_by_label("Счёт", exact=True).fill("Карта A")
        await view.get_by_label("Плательщик", exact=True).select_option("self")
        await view.get_by_label("Владелец счёта", exact=True).select_option("self")
        await view.get_by_label("Категория", exact=True).fill("Тестовая")
        await view.get_by_label("Название", exact=True).fill("Исправленная операция")
        await view.get_by_role("button",name="Подтвердить запись").click()
        await history.get_by_text("Нет записей",exact=False).wait_for()
        records = await st.rows(ledger.STORE)
        assert sum(row["title"] == "Исправленная операция" for row in records) == 1
        await view.get_by_role("button", name="Баланс", exact=True).click()
        account_filter = view.get_by_label("Счёт", exact=True)
        account_id, = await account_filter.select_option(label="Карта A")
        assert account_id != "Карта A"
        await view.get_by_label("Направление", exact=True).select_option("expense")
        assert not await history.get_by_text("Новое поступление", exact=True).is_visible()
        await page.locator("html[data-live=online]").wait_for(state="attached")
        await page.evaluate("() => {const current=Date.now; Date.now=()=>current()+130000;}")
        async with page.expect_response(lambda r: "/api/finance/overview" in r.url, timeout=20000):
            # Вкладку скрыли и вернули через две минуты: одно чтение, фильтры на месте.
            await page.evaluate("""() => { for (const hidden of [true, false]) {
              Object.defineProperty(document, 'hidden', {configurable: true, get: () => hidden});
              document.dispatchEvent(new Event('visibilitychange')); } }""")
        await history.get_by_text("Списано тогда", exact=True).wait_for()
        assert await account_filter.input_value()==account_id
        assert await view.get_by_label("Направление", exact=True).input_value()=="expense"
        await view.locator(".fin-history-detail > summary").click()
        accounts = view.get_by_role("button", name="По счетам")
        if await accounts.get_attribute("aria-expanded") != "true":
            await accounts.click()
        await view.get_by_role("group", name="Валюта счетов").get_by_role("button", name="USD").click()
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        await usd.locator(".fin-lines-plot").press("End")
        assert await usd.locator(".fin-lines-total").inner_text()=="89"
        assert await browser.no_sideways_scroll(page)
        await view.get_by_role("button", name="Источники", exact=True).click()
        sources = view.get_by_role("region", name="Счета")
        card = sources.locator(".fin-source-row", has_text="Карта A")
        assert "89 USD" in await card.inner_text() and "Остаток записан вручную" in await card.inner_text()
        assert await card.get_by_role("button", name="Указать остаток: Карта A").is_visible()
        assert not await view.evaluate("(root) => [...root.childNodes].some(n=>n.nodeType===3&&/^(false|null|undefined)$/.test(n.textContent.trim()))")
        await browser.shot(page, f"synthetic-finance-sources-{width}")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_finance_statement_panel_uses_account_identity_and_stays_read_only(served, chromium):
    await empty_feed()
    day = ledger.today().isoformat()
    for owner, reference, amount in (("self", "mono-a", "-10"), ("mother", "mono-b", "30")):
        await st.put(mono_sync.STORE, owner, {"accounts": {reference: {
            "account": "Одинаковая карта", "currency": "USD", "cursor": 0}}, "since": 1})
        await st.put(mono_sync.CACHE, reference + ":" + day[:7], {"items": {
            "fixture-transaction": {"day": day, "amount": amount}}})

    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        rows = history.locator(".fin-entry")
        await history.get_by_text("Одинаковая карта · Другой владелец", exact=True).wait_for()
        filters = history.get_by_label("Счёт", exact=True)
        own, = await filters.select_option(label="Одинаковая карта · USD · Mono")
        assert await rows.count() == 1
        await rows.locator("summary").click()
        await rows.get_by_text("Источник: выписка Mono", exact=False).wait_for()
        assert await view.locator("form.fin-form").count() == 0
        other, = await filters.select_option(label="Одинаковая карта · USD · Mono · другой владелец")
        assert own != other and await rows.count() == 1
        assert await rows.get_by_text("Одинаковая карта · Другой владелец", exact=True).is_visible()
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_empty_and_unknown_accounts_are_folded_below_the_money(served, chromium, monkeypatch, width):
    await empty_feed()
    monkeypatch.setitem(browser.WIDTHS, 320, 700)
    now = ledger.today()
    await st.put(mono_sync.STORE, "self", {"since": 1, "retry": 1, "accounts": {
        "m1": {"account": "mono · Мои · 1111 · a1b2c3", "currency": "USD", "cursor": 0},
        "m2": {"account": "mono · Мои · Счёт · d4e5f6", "currency": "USD", "cursor": 0},
        "m3": {"account": "mono · Мои · Счёт · 0a1b2c", "currency": "UAH", "cursor": 0},
        "m4": {"account": "mono · Мои · Счёт · 3c4d5e", "currency": "EUR", "cursor": 0}}})
    for name, currency, value in (("Пустая", "EUR", "0"), ("С деньгами", "VND", "10000"), ("Долг", "UAH", "-5"),
                                  ("mono · Мои · 1111 · a1b2c3", "USD", "7")):
        await balances.save(balances.Snapshot(month=now.isoformat()[:7], currency=currency, rev=0, account=name, day=now, balance=value))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        now_card = view.get_by_role("region", name="Текущий баланс")
        await now_card.wait_for()
        assert await now_card.locator("details summary").inner_text() == "Ещё 1 валюта: ноль или остаток неизвестен · с ошибкой чтения: 1"
        assert await now_card.locator('[data-key="tile:EUR"]').is_hidden()
        await view.get_by_role("button", name="Источники", exact=True).click()
        sources = view.get_by_role("region", name="Счета")
        await sources.wait_for()
        await page.wait_for_load_state("networkidle")  # догрузка источников перерисовывает экран
        top = sources.locator(":scope > ul .fin-source-account strong")
        assert await top.all_inner_texts() == ["С деньгами", "mono · Мои · 1111", "Долг"]
        rest = sources.locator("details")
        assert await rest.locator("summary").inner_text() == "Ещё 4 счёта: ноль или остаток неизвестен · с ошибкой чтения: 3"
        await browser.shot(page, f"synthetic-finance-accounts-folded-{width}")
        await rest.locator("summary").click()
        # Хвост остаётся только там, где без него счета не различить.
        assert sorted(await rest.locator(".fin-source-account strong").all_inner_texts()) == [
            "mono · Мои · Счёт · 0a1b2c", "mono · Мои · Счёт · 3c4d5e", "mono · Мои · Счёт · d4e5f6", "Пустая"]
        await rest.get_by_role("button", name="Указать остаток: Пустая").click()  # перерисовка не сворачивает список
        await rest.get_by_label("Остаток Пустая", exact=True).wait_for()
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert not errors
    finally:
        await page.context.close()
