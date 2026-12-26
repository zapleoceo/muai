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
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

chromium, served = browser.chromium, browser.served
pytestmark = pytest.mark.asyncio
RATES = {"USD": "1", "VND": "0.00004", "UAH": "0.025", "EUR": "1.1"}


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

    monkeypatch.setattr(fx_repo, "lookup", lookup)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    today = date(2026, 12, 18)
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
        await accounts.wait_for()
        await page.wait_for_load_state("networkidle")  # догрузка источников перерисовывает экран
        order = await view.locator(":scope > section, :scope > .fin-card").evaluate_all(
            "nodes => nodes.map(n => n.getAttribute('aria-label')).filter(Boolean)")
        assert [o for o in order if o != "Подсказка"] == [
            "Остатки счетов", "Текущий баланс", "Счета", "История транзакций", "Источники и подключения"]
        menu = await view.get_by_role("navigation", name="Разделы финансов").locator("button").evaluate_all(
            "nodes => nodes.map(n => n.firstChild.textContent)")
        assert menu == ["Баланс", "Календарь", "На разбор"]
        now = view.get_by_role("region", name="Текущий баланс")
        assert "≈ 1 041,4 USD" in (await now.inner_text()).replace("\xa0", " ").replace("\u202f", " ")
        chart = view.get_by_role("region", name="Остатки счетов")
        assert "хотя бы за два дня" in await chart.inner_text() and (await chart.bounding_box())["height"] < 220
        assert await view.get_by_role("button", name="Обновить", exact=False).count() == 0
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
            await now.scroll_into_view_if_needed()
            await fits(view)
            await browser.shot(page, f"fin-start-{name}")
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


async def test_history_filters_never_hide_what_waits_for_review(served, chromium, household):
    await journal("unclear", kind="expense", title="Ручная без плательщика", amount="6", day=household, payer="unknown")
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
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
        asked: list[str] = []
        page.on("request", lambda r: asked.append(r.url) if "/api/finance" in r.url else None)
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.get_by_role("region", name="Впереди").wait_for()
        assert [u.split("/api/finance")[1].split("?")[0] for u in asked] == ["/calendar/month"]
        assert not errors
    finally:
        await page.context.close()


async def test_a_late_queue_answer_does_not_replace_the_newer_one(served, chromium, household):
    for key, title, day in (("dec", "Декабрьская неясная", household), ("nov", "Ноябрьская неясная", date(2026, 11, 10))):
        await journal(key, kind="expense", title=title, amount="6", day=day, payer="unknown")
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    release, asked = asyncio.Event(), []

    async def queue(route):
        month = route.request.url.split("month=")[1]
        asked.append(month)
        answer = await (await route.fetch()).json()
        if month == "2026-12":
            await release.wait()
        # Журнал приходит в очередь за любой месяц: в каждом ответе остаётся своя строка, чтобы их различить.
        await route.fulfill(json={**answer, "items": [r for r in answer["items"] if r["movement_day"].startswith(month)]})

    try:
        await page.route("**/api/finance/queue?**", queue)
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await view.get_by_text("Собираем очередь…", exact=True).wait_for()
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_label("Период", exact=True).fill("2026-11")
        await view.locator(".fin-month", has_text="ноябрь 2026").wait_for()
        await view.get_by_role("button", name="Баланс и история", exact=True).click()
        newer, late = (view.get_by_text(title, exact=True) for title in ("Ноябрьская неясная", "Декабрьская неясная"))
        await newer.wait_for()
        async with page.expect_event("requestfinished", lambda r: "/queue?" in r.url and "month=2026-12" in r.url):
            release.set()
        await page.evaluate("() => new Promise(done => setTimeout(done, 500))")  # экран успел бы нарисовать поздний ответ
        assert await newer.is_visible() and await late.count() == 0
        assert asked[:2] == ["2026-12", "2026-11"]
        assert not errors
    finally:
        release.set()
        await page.context.close()


async def test_older_page_joins_the_history(served, chromium, household):
    page, errors = await browser.open_console(chromium, served, 1280, "#tasks")
    asked: list[str] = []

    async def overview(route):
        report = await (await route.fetch(url=route.request.url.split("?")[0])).json()
        if "?" not in route.request.url:
            return await route.fulfill(json={**report, "next": {"before": "fixture"}})
        asked.append(route.request.url.split("?")[1])
        known = next(row for row in report["items"] if row["title"] == "Рынок")
        older = {**known, "id": "older", "title": "Ранняя покупка", "day": "2026-08-02", "movement_day": "2026-08-02"}
        return await route.fulfill(json={**report, "items": [known, older], "next": None})

    try:
        await page.route("**/api/finance/overview**", overview)
        await page.evaluate("location.hash='finance'")
        history = browser.window(page, "finance").get_by_role("region", name="История транзакций")
        more = history.get_by_role("button", name="Загрузить более ранние операции")
        await more.wait_for()
        assert await history.get_by_text("Ранняя покупка", exact=True).count() == 0
        await more.click()
        await history.get_by_text("Ранняя покупка", exact=True).wait_for(timeout=8000)
        assert await history.get_by_text("Рынок", exact=True).count() == 1  # знакомая строка второй раз не встаёт
        assert await history.get_by_text("Кафе Луна", exact=True).count() == 1
        assert await more.count() == 0 and asked == ["before=fixture"]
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
        await view.get_by_role("button", name="Указать остаток: Наличные").click()
        await view.get_by_label("Остаток Наличные", exact=True).fill("1 000 000")
        await view.get_by_role("button", name="Сохранить остаток").click()
        row = view.locator('.fin-source-row[data-key="VND:Наличные"]')
        await row.get_by_text("1 000 000 VND").wait_for()
        assert await view.get_by_label("Остаток Наличные", exact=True).count() == 0
        assert not errors
    finally:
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
