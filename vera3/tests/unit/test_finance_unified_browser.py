import time
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.finance import balances, ledger, mono_sync
from dashboard.console.studio_team import state as st
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.room import tasks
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
        assert await navigation.evaluate(
            "n => new Set(Array.from(n.children, c => Math.round(c.getBoundingClientRect().top))).size === 1"
        )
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
        await candidate.click()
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
        await view.get_by_role("button", name="Обзор", exact=True).click()
        account_filter = view.get_by_label("Счёт", exact=True)
        account_id, = await account_filter.select_option(label="Карта A")
        assert account_id != "Карта A"
        await view.get_by_label("Направление", exact=True).select_option("expense")
        assert not await history.get_by_text("Новое поступление", exact=True).is_visible()
        await page.locator("html[data-live=online]").wait_for(state="attached")
        await page.evaluate("() => {const current=Date.now; Date.now=()=>current()+130000;}")
        async with page.expect_response(lambda r: "/api/finance/overview" in r.url, timeout=20000):
            await tasks.claim(room="main", task_id="finance-refresh", agent="fixture", lease_seconds=900)
        await history.get_by_text("Списано тогда", exact=True).wait_for()
        assert await account_filter.input_value()==account_id
        assert await view.get_by_label("Направление", exact=True).input_value()=="expense"
        usd = view.get_by_role("figure", name="Остатки счетов в USD")
        await usd.locator(".fin-lines-plot").press("End")
        assert await usd.locator(".fin-lines-total").inner_text()=="89"
        assert await browser.no_sideways_scroll(page)
        # Поиск в истории сужает список, не трогая отбор по счёту и направлению.
        await history.get_by_label("Найти операцию", exact=True).fill("тогда")
        await history.get_by_text("Списано тогда", exact=True).wait_for()
        await history.get_by_label("Найти операцию", exact=True).fill("нет такой операции")
        await history.get_by_text("По запросу ничего не найдено", exact=False).wait_for()
        assert await account_filter.input_value() == account_id
        await history.get_by_label("Найти операцию", exact=True).fill("")
        # Вкладки «Источники» нет: счёт, источник и обновление видны у счёта на «Обзоре».
        assert await view.get_by_role("button", name="Источники", exact=True).count() == 0
        assert await view.get_by_role("button", name="Транзакции", exact=True).count() == 0
        sources = view.get_by_role("region", name="Счета", exact=True)
        await sources.get_by_text("Карта A", exact=True).wait_for()
        await sources.get_by_role("list", name="Текущий баланс").wait_for()
        assert await sources.get_by_text("По выпискам / Нет подключения", exact=True).count() == 2
        assert await sources.get_by_text("Дата баланса: "+old.isoformat(), exact=True).count() == 2
        assert await sources.get_by_text("Получение данных: не подтверждена", exact=True).count() == 2
        assert not await view.evaluate("(root) => [...root.childNodes].some(n=>n.nodeType===3&&/^(false|null|undefined)$/.test(n.textContent.trim()))")
        await browser.shot(page, f"synthetic-finance-sources-{width}")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_finance_statement_panel_uses_account_identity_and_stays_read_only(served, chromium):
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
        await history.get_by_text("Только выписка · Другой владелец", exact=True).wait_for()
        filters = history.get_by_label("Счёт", exact=True)
        own, = await filters.select_option(label="Одинаковая карта · USD · Mono")
        assert await rows.count() == 1
        await rows.locator("summary").click()
        await rows.get_by_text("Источник: выписка Mono", exact=False).wait_for()
        assert await view.locator("form.fin-form").count() == 0
        other, = await filters.select_option(label="Одинаковая карта · USD · Mono · другой владелец")
        assert own != other and await rows.count() == 1
        assert await rows.get_by_text("Только выписка · Другой владелец", exact=True).is_visible()
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_finance_calendar_marks_only_same_month_nightly_snapshot(served, chromium):
    month = ledger.today().isoformat()[:7]
    await st.put("finance_calendar_snapshot", "latest", {"month": "2000-01", "as_of_day": "2000-01-02"})
    today = ledger.today()
    rec = ledger.Record(rev=0, kind="expense", title="Покупка дня", amount="12", currency="USD", day=today, account="Карта")
    await st.edit(ledger.STORE, "calendar-day", 0, {**rec.clean(), "source": "Fixture"})
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.get_by_text("Текущий прогноз по журналу", exact=False).wait_for()
        # Раньше календарь читал только плановые платежи журнала и был пуст; теперь в дне видны движения.
        summary = view.get_by_role("list", name="Итоги месяца")
        await summary.get_by_text("Расходы · USD", exact=True).wait_for()
        cell = view.get_by_role("group", name="Дни месяца").get_by_role(
            "button", name=".".join(reversed(today.isoformat().split("-"))) + " · USD: доход 0, расход 12", exact=False)
        assert "−12" in await cell.inner_text()
        await cell.click()
        await view.get_by_role("region", name="Операции дня").get_by_text("Покупка дня", exact=True).wait_for()
        await view.get_by_role("button", name="Весь месяц").click()
        marker = view.get_by_text("Ночной пересчёт подтверждён", exact=False)
        assert await marker.count() == 0
        stamp = month + "-01"
        await st.put("finance_calendar_snapshot", "latest", {"month": month, "as_of_day": stamp})
        await view.get_by_role("button", name="Обновить финансы", exact=True).click()
        await marker.wait_for()
        assert await marker.inner_text() == "Ночной пересчёт подтверждён · " + ".".join(reversed(stamp.split("-")))
        await view.get_by_role("group", name="Дни месяца").get_by_role("button", name=".".join(
            reversed(stamp.split("-"))), exact=False).click()
        await view.get_by_role("button", name="Весь месяц").wait_for()
        await view.get_by_role("button", name="Весь месяц").click()
        await view.get_by_role("button", name="Запланировать").wait_for()
        await browser.shot(page, "synthetic-finance-full-calendar-375")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_zero_balances_hide_only_when_confirmed_today(served, chromium, monkeypatch, width):
    monkeypatch.setitem(browser.WIDTHS, 320, 700)
    now = ledger.today()
    for name, currency, day, value in (("Пустая", "USD", now, "0"), ("С деньгами", "VND", now, "10000"),
                                       ("Старый ноль", "EUR", now - timedelta(days=3), "0")):
        await balances.save(balances.Snapshot(month=day.isoformat()[:7], currency=currency,
                                              rev=0, account=name, day=day, balance=value))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        sources = view.get_by_role("region", name="Счета", exact=True)
        names = sources.locator(".fin-source-account strong")
        toggle = sources.get_by_label("Показывать нулевые балансы", exact=True)
        await sources.wait_for()
        assert await toggle.is_checked() and await names.count() == 3
        assert (await sources.locator(".fin-zero-toggle").bounding_box())["height"] <= 48  # one line of text
        await toggle.click()
        await sources.get_by_text("Скрыто счетов с нулём: 1", exact=False).wait_for()
        assert sorted(await names.all_inner_texts()) == ["С деньгами", "Старый ноль"]
        await browser.shot(page, f"synthetic-finance-zero-hidden-{width}")
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        # The choice survives a reload, and the account comes back when asked for.
        await page.reload()
        await sources.wait_for()
        assert not await toggle.is_checked() and await names.count() == 2
        await toggle.click()
        await names.get_by_text("Пустая", exact=True).wait_for()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_a_zero_that_lost_its_proof_comes_back(served, chromium):
    now = ledger.today()
    for name in ("Банк", "Наличные"):
        await balances.save(balances.Snapshot(month=now.isoformat()[:7], currency="USD" if name == "Банк" else "VND",
                                              rev=0, account=name, day=now, balance="0"))
    page, errors = await browser.open_console(chromium, served, 1280, "#agents-live")
    contact: dict = {}

    async def linked(route):
        if contact.get("down"):
            await route.fulfill(status=503, body="{}")
            return
        response = await route.fetch()
        body = await response.json()
        for row in body["connections"]:
            if row["account"] == "Банк":
                row |= {"connection": "Mono", "contact": contact["at"]}
        await route.fulfill(response=response, json=body)

    await page.route("**/finance/overview*", linked)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        names = view.get_by_role("region", name="Счета", exact=True).locator(".fin-source-account strong")
        await page.evaluate("localStorage.setItem('vera-os.finance.zeroBalances', 'false')")

        async def shown() -> list[str]:
            await page.evaluate("location.hash = '#finance'")
            await page.reload()
            await view.get_by_label("Показывать нулевые балансы").wait_for()
            return sorted(await names.all_inner_texts())

        contact["at"] = int(time.time()) - 60
        assert await shown() == []
        for lost in (int(time.time()) - 4 * 3600, None):
            contact["at"] = lost
            assert await shown() == ["Банк"]
        # The page stays open past midnight: yesterday's zeros are not confirmed any more.
        contact["at"] = int(time.time()) - 60
        assert await shown() == []
        await page.evaluate("() => {const real=Date.now; Date.now=()=>real()+86400000;}")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.get_by_role("button", name="Обзор", exact=True).click()
        await names.get_by_text("Наличные", exact=True).wait_for()
        assert await names.count() == 2
        # A failed background read keeps the old rows on screen, so nothing may be hidden.
        assert await shown() == []
        await page.locator("html[data-live=online]").wait_for(state="attached")
        contact["down"] = True
        await page.evaluate("() => {const real=Date.now; Date.now=()=>real()+130000;}")
        await tasks.claim(room="main", task_id="finance-refresh-down", agent="fixture", lease_seconds=900)
        await names.get_by_text("Наличные", exact=True).wait_for()
        assert await names.count() == 2
        assert not [e for e in errors if "503" not in e]
    finally:
        await page.context.close()
