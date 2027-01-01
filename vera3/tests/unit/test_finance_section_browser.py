"""Раздел «Финансы» целиком в Chromium: баланс и счета, календарь, старые переходы. Имена и суммы выдуманы."""
from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta

import pytest
import pytest_asyncio
import test_console_browser as browser
from dashboard.console.finance import balances, fx_repo, ledger, mono_sync
from dashboard.console.studio_team import state as st
from finance_feed_schema import empty_feed
from page_clock import on_day
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

real_chromium, served = browser.chromium, browser.served
pytestmark = pytest.mark.asyncio
TODAY = date(2026, 12, 18)
RATES = {"USD": "1", "VND": "0.00004", "UAH": "0.025", "EUR": "1.1"}


@pytest.fixture
def chromium(real_chromium):
    """Страница живёт в том же дне, что и данные `household`."""
    return on_day(real_chromium, TODAY)


def back(day: date, months: int) -> date:
    for _ in range(months):
        day = day.replace(day=1) - timedelta(days=1)
    return day


async def journal(key: str, **fields) -> None:
    record = ledger.Record(**{"rev": 0, "currency": "USD", "account": "Карта Альфа", "payer": "self", "account_owner": "self", **fields})
    await st.edit(ledger.STORE, key, 0, {**record.clean(), "source": "Вручную"})


@pytest_asyncio.fixture
async def household(served, monkeypatch) -> date:
    """Вымышленное хозяйство: подключённый банк, банк с ошибкой, наличные, почта, подписка, долг и план."""
    async def lookup(base: str, quote: str) -> dict:
        return {"base": base, "quote": quote, "rate": RATES.get(base), "gap": base not in RATES, "reason": None,
                "source": "fixture", "quoted_at": None, "stale": False, "approximate": False}

    await empty_feed()
    monkeypatch.setattr(fx_repo, "lookup", lookup)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    today = TODAY
    monkeypatch.setattr(ledger, "today", lambda: today)
    stamp = int(time.time())
    await st.put(mono_sync.STORE, "self", {"since": 1, "last": stamp, "retry": stamp + 60, "accounts": {
        "a": {"account": "Карта Альфа", "currency": "UAH", "active": True, "cursor": 0,
              "credit": 0, "net": "5400.00", "recent": stamp}}})
    await st.put(mono_sync.CACHE, "a:2026-12", {"items": {
        "s1": {"day": "2026-12-03", "amount": "-420", "at": stamp}, "s2": {"day": "2026-12-11", "amount": "2600", "at": stamp}}})
    for name, currency, value in (("Карта Альфа", "UAH", "5400"), ("Наличные", "VND", "2350000"), ("Карта Бета", "USD", "812.4"),
                                  ("Пустая карта", "USD", "0")):
        rev = (await st.find(balances.STORE, currency) or {}).get("rev", 0)
        await balances.save(balances.Snapshot(month="2026-12", currency=currency, rev=rev, account=name, day=today, balance=value))
    for n in range(1, 4):
        await journal(f"host-{n}", kind="expense", title="Хостинг Пример", amount="12", category="Хостинг", day=back(today, n).replace(day=22),
                      account="Карта Бета")
    for key, kind, title, amount, day in (("cafe", "expense", "Кафе Луна", "7.5", 3), ("shop", "expense", "Рынок", "18", 9),
                                          ("sale", "income", "Продажа велосипеда", "140", 11), ("fuel", "expense", "Заправка", "1250000", 16)):
        await journal(key, kind=kind, title=title, amount=amount, day=date(2026, 12, day), currency="VND" if key == "fuel" else "USD",
                      account="Наличные" if key == "fuel" else "Карта Бета")
    await journal("rent", kind="bill", title="Аренда студии", amount="300", day=date(2026, 12, 28), repeat="monthly")
    await journal("debt", kind="receivable", title="Долг друга", amount="50", day=date(2026, 12, 5))
    async with get_session() as db:
        db.add(EventRow(source="gmail", project="personal", account="fixture", source_event_id="m1", triage_status="done",
                        occurred_at=utc_naive_now().replace(year=2026, month=12, day=9, hour=3), content_text="Transaction 11 USD"))
    return today


async def fits(view) -> None:
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert await view.evaluate("""el => [...el.querySelectorAll('.fin-cell, .fin-tile, .fin-source-row, .fin-ahead')]
        .every(n => n.scrollWidth <= n.clientWidth + 1)"""), "содержимое вылезает из клетки"


@pytest.mark.parametrize(("width", "height"), [(375, 812), (768, 1024), (1280, 900), (2560, 1300)])
async def test_balance_accounts_and_calendar(served, chromium, monkeypatch, household, width, height):
    monkeypatch.setitem(browser.WIDTHS, width, height)
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        accounts = view.get_by_role("region", name="Счета", exact=True)
        await view.get_by_role("region", name="История транзакций").wait_for()
        await page.wait_for_load_state("networkidle")  # догрузка источников перерисовывает экран
        order = await view.locator(":scope > section, :scope > .fin-card").evaluate_all(
            "nodes => nodes.map(n => n.getAttribute('aria-label')).filter(Boolean)")
        assert [o for o in order if o != "Подсказка"] == [
            "Остатки счетов", "История транзакций"]
        hero = view.get_by_role("region", name="Остатки счетов")
        assert await hero.locator(":scope > .fin-now:first-child").count() == 1
        graph = hero.get_by_role("region", name="История и прогноз баланса")
        await graph.get_by_role("slider", name="День графика").wait_for()
        assert await graph.locator(".fin-centered-today").get_attribute("x1") == "500"
        assert not await hero.locator(".fin-history-detail").evaluate("el => el.open")
        await hero.locator(".fin-history-detail > summary").click()
        assert await hero.get_by_role("region", name="Все счета").count() == 1
        menu = await view.get_by_role("navigation", name="Разделы финансов").locator("button").evaluate_all(
            "nodes => nodes.map(n => n.firstChild.textContent)")
        assert menu == ["Баланс", "Календарь", "На разбор", "Источники"]
        now = view.get_by_role("region", name="Текущий баланс")
        assert "≈ 1 041,4 USD" in (await now.inner_text()).replace("\xa0", " ").replace("\u202f", " ")
        chart = hero.locator(".fin-trend")
        assert "хотя бы за два дня" in await chart.inner_text() and (await chart.bounding_box())["height"] < 220
        assert await view.get_by_role("button", name="Обновить", exact=False).count() == 0
        for dark in (False, True):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            await now.scroll_into_view_if_needed()
            await fits(view)
            await browser.shot(page, f"fin-start-{width}-{'dark' if dark else 'light'}")
        await view.get_by_role("button", name="Источники", exact=True).click()
        await accounts.wait_for()
        assert await view.get_by_role("region", name="История транзакций").count() == 0
        assert await accounts.locator(":scope > ul .fin-source-row").count() == 3  # пустая карта свёрнута
        mono = accounts.locator(".fin-source-row", has_text="Карта Альфа")
        for words in ("Прямое подключение · Mono", "Обновлено", "Последняя проверка банка не удалась"):
            assert words in await mono.inner_text()
        assert "Остаток записан вручную" in await accounts.locator(".fin-source-row", has_text="Наличные").inner_text()
        links = view.get_by_role("region", name="Источники и подключения")
        await links.locator(".fin-source-row").first.wait_for()
        for dark in (False, True):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            name = f"{width}-{'dark' if dark else 'light'}"
            await fits(view)
            await links.scroll_into_view_if_needed()
            await browser.shot(page, f"fin-links-{name}")
        await mono.get_by_role("button", name="Настроить").click()
        assert await view.locator(".fin-mono").evaluate("n => n.open")
        await view.locator(".fin-mono > summary").click()

        await view.get_by_role("button", name="Календарь", exact=True).click()
        ahead = view.get_by_role("region", name="Впереди")
        await ahead.get_by_text("Хостинг Пример", exact=True).first.wait_for()
        text = (await ahead.inner_text()).replace("\xa0", " ")
        for words in ("Прогноз: списаний примерно раз в месяц подряд 3", "Ваша запись в журнале, повторяется каждый месяц",
                      "срок прошёл, оплата не отмечена", "≈ −12 USD", "−300 USD", "+50 USD"):
            assert words in text
        for dark in (False, True):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            name = f"{width}-{'dark' if dark else 'light'}"
            await view.get_by_role("group", name="Дни месяца").scroll_into_view_if_needed()
            await fits(view)
            await browser.shot(page, f"fin-calendar-{name}")
        days = view.get_by_role("group", name="Дни месяца")
        await days.locator('[data-key="day:2026-12-09"]').click()
        panel = view.get_by_role("region", name="Выбранный день")
        assert "Рынок" in await panel.locator('[data-state="fact"]').inner_text()
        assert "в суммы дня не входят" in await panel.locator('[data-state="review"]').inner_text()
        await browser.shot(page, f"fin-day-{width}")
        await days.locator('[data-key="day:2026-12-22"]').click()
        await panel.get_by_role("heading", name="Ожидается").wait_for()
        assert await panel.locator('[data-state="fact"]').count() == 0
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_account_question_accept_undo_and_decline(served, chromium, household):
    await journal("unknown-bank", kind="expense", title="Новый счёт", account="Пример", amount="6", day=household,
                  payer="unknown", account_owner="unknown")
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        history = browser.window(page, "finance").locator(".fin-page").get_by_role("region", name="История транзакций")
        entry = history.locator('.fin-entry[data-key="unknown-bank"]')
        await entry.get_by_role("button", name="Мой счёт", exact=True).click()
        undo = entry.get_by_text("Отменить ответ о счёте", exact=True)
        await undo.wait_for(state="attached")
        assert (await st.require(ledger.STORE, "unknown-bank"))["account_owner"] == "self"
        await entry.locator("summary").first.click()
        await undo.click()
        await entry.get_by_role("button", name="Не мой", exact=True).click()
        await undo.wait_for(state="attached")
        assert (await st.require(ledger.STORE, "unknown-bank"))["account_owner"] == "other"
        assert not errors
    finally:
        await page.context.close()


async def test_calendar_keeps_refunds_and_settlements_out_of_income(served, chromium, household):
    await journal("back", kind="refund", title="Возврат покупки", amount="5", day=TODAY)
    await journal("lent", kind="receivable", title="Возврат займа", amount="70",
                  day=date(2027, 1, 3), settled=TODAY)
    await journal("borrowed", kind="payable", title="Погашение займа", amount="25",
                  day=date(2026, 11, 30), settled=TODAY)
    page, errors = await browser.open_console(chromium, served, 375, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        totals = view.locator(".fin-month-totals")
        for label, value in (("Доходы", "140 USD"), ("Возвраты покупок", "5 USD"),
                             ("Поступило по долгам", "70 USD"), ("Выплачено по долгам", "25 USD")):
            tile = totals.get_by_text(label, exact=True).locator("..")
            assert value in (await tile.inner_text()).replace("\xa0", " ")
        legend = await view.locator(".fin-month-keys").inner_text()
        assert not any(c.isdigit() for c in legend)
        await view.locator('[data-key="day:2026-12-18"]').click()
        panel = view.get_by_role("region", name="Выбранный день")
        await panel.get_by_role("heading", name="Возвраты покупок · 1").wait_for()
        await panel.get_by_role("heading", name="Расчёты по долгам · 2").wait_for()
        assert "+ 75 USD" in await panel.locator(".fin-day-sums").inner_text()
        await fits(view)
        assert not errors
    finally:
        await page.context.close()


async def test_history_filters_never_hide_what_waits_for_review(served, chromium, household):
    await journal("unclear", kind="expense", title="Ручная без плательщика", amount="6", day=household, payer="unknown")
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        graph = view.get_by_role("region", name="История и прогноз баланса").get_by_role("slider", name="День графика")
        await graph.wait_for()
        await graph.evaluate("el => el.dataset.balanceProbe = 'shared'")
        asked: list[str] = []
        page.on("request", lambda r: asked.append(r.url.split("/api/finance")[1].split("?")[0])
                if "/api/finance" in r.url else None)
        calendar_reads = {"/calendar/month", "/balance/centered"}
        await history.get_by_label("Счёт", exact=True).select_option(label="Карта Альфа · UAH · Mono")
        await history.get_by_label("Направление", exact=True).select_option("income")
        await history.get_by_label("Поиск по операциям", exact=True).press_sequentially("нет такой")
        await history.get_by_text("Нет записей по этому отбору", exact=False).wait_for()
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await history.get_by_text("Ручная без плательщика", exact=True).wait_for()
        assert await history.locator(".fin-entry").count() == 2  # ручная запись и письмо
        for label in ("Счёт", "Направление", "Поиск по операциям"):
            assert await history.get_by_label(label, exact=True).input_value() == ""
        await view.get_by_role("button", name="Баланс", exact=True).click()
        assert await history.get_by_label("Направление", exact=True).input_value() == "income"
        assert calendar_reads.isdisjoint(asked)
        asked.clear()

        await view.get_by_role("button", name="Календарь", exact=True).click()
        graph = view.get_by_role("region", name="История и прогноз баланса").get_by_role("slider", name="День графика")
        await view.get_by_role("region", name="Впереди").wait_for()
        await graph.wait_for()
        assert asked == ["/calendar/month"]
        assert await graph.get_attribute("data-balance-probe") == "shared"

        asked.clear()
        await view.get_by_role("button", name="Баланс", exact=True).click()
        await history.get_by_label("Направление", exact=True).select_option("expense")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await graph.wait_for()
        assert calendar_reads.isdisjoint(asked)
        assert not errors
    finally:
        await page.context.close()


async def test_forecast_becomes_a_plan_only_after_saving(served, chromium, household):
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        before = len(await st.rows(ledger.STORE))
        await view.get_by_role("button", name="Создать ежемесячный план: Хостинг Пример").first.click()
        assert await view.get_by_label("Повтор", exact=True).input_value() == "monthly"
        assert await view.get_by_label("Сумма", exact=True).input_value() == "12"
        assert len(await st.rows(ledger.STORE)) == before
        await view.get_by_text("Сохранить", exact=True).click()
        await view.get_by_role("button", name="Открыть: Хостинг Пример").first.wait_for()
        assert await view.get_by_role("button", name="Создать ежемесячный план: Хостинг Пример").count() == 0
        assert len(await st.rows(ledger.STORE)) == before + 1
        await view.get_by_role("button", name="Следующий месяц").click()
        await view.get_by_role("heading", name="Январь 2027").wait_for()
        await view.locator('[data-key="day:2027-01-22"]').wait_for()
        await view.get_by_role("button", name="Сегодня", exact=True).click()
        await view.get_by_role("heading", name="Декабрь 2026").wait_for()
        assert not errors
    finally:
        await page.context.close()


async def test_balance_without_a_connection_is_set_in_the_list(served, chromium, household):
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Источники", exact=True).click()
        await view.get_by_role("button", name="Указать остаток: Наличные").click()
        await view.get_by_label("Остаток Наличные", exact=True).fill("1 000 000")
        await view.get_by_role("button", name="Сохранить остаток").click()
        row = view.locator('.fin-source-row[data-key="VND:Наличные"]')
        await row.get_by_text("1 000 000 VND").wait_for()
        assert await view.get_by_label("Остаток Наличные", exact=True).count() == 0
        assert not errors
    finally:
        await page.context.close()


async def test_late_feed_state_keeps_the_typed_balance(served, chromium, household):
    page, errors = await browser.open_console(chromium, served, 1280)
    release = asyncio.Event()

    async def late(route):
        await release.wait()
        await route.continue_()

    await page.context.route("**/api/finance/feed/state", late)
    try:
        await page.evaluate("location.hash = 'finance'")
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Источники", exact=True).click()
        await view.get_by_role("button", name="Указать остаток: Наличные").click()
        field = view.get_by_label("Остаток Наличные", exact=True)
        await field.fill("1 000 000")
        await field.evaluate("el => { el.old = true; }")
        release.set()
        await page.wait_for_function("""() => {
          const field = document.querySelector('[aria-label="Остаток Наличные"]');
          return field && !field.old;
        }""")
        assert await field.input_value() == "1 000 000"
        assert not errors
    finally:
        release.set()
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_possible_repeat_of_a_debt_stands_apart_from_the_totals(served, chromium, household, width):
    await journal("owes", kind="receivable", title="Мастерская Дуб", amount="90", currency="EUR", day=date(2027, 1, 15))
    for n in range(1, 4):
        await journal(f"oak-{n}", kind="income", title="Мастерская Дуб", amount="100", day=back(date(2026, 12, 18), n).replace(day=20),
                      account="Карта Бета")
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        doubt = view.locator(".fin-ahead-group", has=page.get_by_role("heading", name="Под вопросом, в итоги не входит"))
        await doubt.scroll_into_view_if_needed()
        text = (await doubt.inner_text()).replace("\xa0", " ")
        assert "Мастерская Дуб" in text and "≈ +100 USD" in text and "Неподтверждённая оценка" in text
        tile = view.locator(".fin-tile", has_text="Ещё ждём поступлений")
        assert "100" not in await tile.inner_text()
        await fits(view)
        await browser.shot(page, f"fin-doubt-{width}")
        assert not errors
    finally:
        await page.context.close()


async def test_balance_centered_filters_keep_zero_with_plan_and_share_calendar(served, chromium, household):
    rev = (await st.find(balances.STORE, "USD"))["rev"]
    await balances.save(balances.Snapshot(month="2026-12", currency="USD", rev=rev,
                                          account="Нулевой план", day=TODAY, balance="0"))
    await journal("zero-plan", kind="bill", title="Проверочный план", amount="5",
                  day=TODAY + timedelta(days=1), account="Нулевой план")
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        graph = view.get_by_role("region", name="История и прогноз баланса")
        slider = graph.get_by_role("slider", name="День графика")
        await slider.wait_for()
        labels = await graph.locator('input[name="account"]').evaluate_all(
            "nodes => nodes.map(n => n.parentElement.textContent)")
        assert any("Нулевой план" in label for label in labels)
        assert not any("Пустая карта" in label for label in labels)
        await view.locator(".fin-history-detail > summary").click()
        wallet = view.get_by_role("region", name="Все счета")
        assert await wallet.get_by_role("button", name="Нулевой план", exact=False).is_visible()
        assert await wallet.get_by_role("button", name="Пустая карта", exact=False).count() == 0
        await view.locator(".fin-history-detail > summary").click()

        await graph.locator('select[name="days"]').select_option("7")
        await graph.get_by_text("Источники · все", exact=True).click()
        await graph.get_by_role("checkbox", name="Mono", exact=True).check()
        async with page.expect_response(lambda r: "/balance/centered?" in r.url and "source=Mono" in r.url):
            await graph.get_by_role("button", name="Применить", exact=True).click()
        await slider.wait_for()
        assert await slider.get_attribute("max") == "14"
        assert "из 1 счетов" in await graph.inner_text()
        await slider.evaluate("el => el.dataset.balanceProbe = 'same-chart'")
        asked = []
        page.on("request", lambda r: asked.append(r.url) if "/balance/centered?" in r.url else None)
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await slider.wait_for()
        assert await slider.get_attribute("data-balance-probe") == "same-chart"
        await view.get_by_role("button", name="Баланс", exact=True).click()
        await slider.wait_for()
        assert await graph.locator('select[name="days"]').input_value() == "7"
        assert await graph.locator('input[name="source"][value="Mono"]').is_checked()
        assert not asked
        assert not errors
    finally:
        await page.context.close()
