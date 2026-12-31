"""Ежедневные оценки по всей истории: регулярное, переменное, диапазон, уверенность. Все данные выдуманы."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console.finance import (
    confidence,
    estimates_nightly,
    estimates_store,
    irregular,
    ledger,
    recurring,
)
from dashboard.console.finance.recurring import Move
from dashboard.console.studio_team import state as st
from test_finance_calendar_month import dump, journal
from test_finance_irregular import MONDAY, TODAY, history

NIGHT = datetime(2026, 12, 30, 20, tzinfo=UTC)  # 31.12 03:00 по местному времени


def moves(name: str, *points: tuple[str, int], direction: str = "in") -> list[Move]:
    return [Move(date.fromisoformat(day), Decimal(amount), "USD", direction, name, "Счёт") for day, amount in points]


def test_quarterly_dividends_and_a_yearly_subscription_are_due_only_in_their_month():
    [quarter] = recurring.find(moves("Тестовый фонд", ("2026-04-15", 50), ("2026-07-15", 55), ("2026-10-15", 60)), TODAY)
    assert quarter.months == 3 and quarter.due(date(2027, 1, 1)) == date(2027, 1, 15)
    assert quarter.due(date(2027, 2, 1)) is None
    [year] = recurring.find(moves("Тестовый домен", ("2025-02-10", 12), ("2026-02-10", 12), direction="out"), TODAY)
    assert year.months == 12 and year.due(date(2027, 2, 1)) == date(2027, 2, 10)
    assert recurring.find(moves("Лавка", ("2025-02-10", 12), ("2026-02-10", 12), direction="out"), TODAY) == []


def test_whole_history_counts_and_recent_weeks_weigh_more():
    rows = history(60)
    for row in rows:
        row["amount"] = "100" if date.fromisoformat(row["movement_day"]) >= MONDAY - timedelta(weeks=10) else "20"
    [item] = irregular.profiles(rows, [], TODAY)
    assert item["sample_weeks"] == 59
    assert Decimal(47) < item["center"] < Decimal(60)  # простое среднее было бы около 33


def test_one_off_purchase_is_dropped_but_a_repeated_big_shop_stays():
    rows = history(20)
    rows.append({**rows[3], "id": "one-off", "amount": "9000"})
    [item] = irregular.profiles(rows, [], TODAY)
    assert item["excluded_outliers"] == 1 and item["center"].quantize(Decimal("0.01")) == 70
    small = [{**r, "id": f"{r['id']}-{n}", "amount": "3"} for r in history(20) for n in range(4)]
    [item] = irregular.profiles(rows[:-1] + small, [], TODAY)
    assert item["excluded_outliers"] == 0 and item["center"].quantize(Decimal("0.01")) == 82


def test_short_history_is_wide_and_unsure_and_an_abandoned_category_is_silent():
    rows = history(6)
    for n, row in enumerate(rows):
        row["amount"] = str(40 + 10 * n)
    [item] = irregular.profiles(rows, [], TODAY)
    assert item["confidence"] == confidence.LOW
    assert (item["low"], item["high"]) == (Decimal(40), Decimal(80))
    assert irregular.profiles(history(40)[12:], [], TODAY) == []
    [steady] = irregular.profiles(history(40), [], TODAY)
    assert steady["confidence"] == confidence.HIGH


@pytest_asyncio.fixture
async def household(sqlite_db, monkeypatch):
    """Зарплата, дивиденды, аренда, подписка, еда; рядом перевод себе и разовая покупка."""
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    for n, month in enumerate(("2026-09", "2026-10", "2026-11", "2026-12")):
        for key, kind, title, category, amount, day in (
                ("pay", "income", "Тестовый работодатель", "Зарплата", "900", "06"),
                ("rent", "expense", "Аренда квартиры", "Жильё", "300", "03"),
                ("sub", "expense", "Тестовая подписка", "Подписки", "10", "12")):
            await journal(f"{key}-{n}", kind=kind, title=title, category=category, amount=amount,
                          day=f"{month}-{day}", account="Счёт")
        await journal(f"self-{n}", kind="transfer", title="Между своими", amount="500", day=f"{month}-20",
                      account="Счёт", target="Копилка", target_currency="USD", target_amount="500")
    for n, day in enumerate(("2026-04-15", "2026-07-15", "2026-10-15")):
        await journal(f"dividend-{n}", kind="income", title="Тестовый фонд", category="Дивиденды", amount="50",
                      day=day, account="Счёт")
    for row in history(20):
        await journal(f"food-{row['id']}", kind="expense", title=row["title"], category="Еда", amount="70",
                      day=row["movement_day"], account="Счёт")
    await journal("one-off", kind="expense", title="Разовая покупка", category="Еда", amount="5000",
                  day="2026-11-10", account="Счёт")
    await journal("opening", kind="opening", title="Остаток", amount="1000", day=TODAY.isoformat(), account="Счёт")


@pytest.mark.asyncio
async def test_daily_pass_saves_each_estimate_once_and_touches_nothing_else(household):
    before = await dump()
    assert not await estimates_nightly.nightly(datetime(2026, 12, 30, 18, tzinfo=UTC))  # 01:00, ещё рано
    assert await estimates_nightly.nightly(NIGHT)
    assert not await estimates_nightly.nightly(NIGHT + timedelta(hours=5))
    saved = await st.find(estimates_store.STORE, "2026-12-31")
    found = {(i["type"], i["category"], i["direction"]): i for i in saved["items"]}
    assert set(found) == {("regular", "Зарплата", "in"), ("regular", "Дивиденды", "in"), ("regular", "Жильё", "out"),
                          ("regular", "Подписки", "out"), ("weekly", "Еда", "out")}
    assert len(saved["items"]) == 5
    assert all(i["account_id"] and i["currency"] == "USD" and i["confidence"] for i in saved["items"])
    assert found["weekly", "Еда", "out"]["amount"] == "70.00" and found["weekly", "Еда", "out"]["excluded_outliers"] == 1
    assert found["regular", "Дивиденды", "in"]["day"] == "2027-01-15"
    after = await dump()
    assert [row for row in after if estimates_store.STORE not in str(row)] == before


@pytest.mark.asyncio
async def test_chart_separates_estimates_from_plans_and_names_the_saved_day(household):
    await journal("plan", kind="bill", title="Аренда квартиры", category="Жильё", amount="310", day="2027-01-03", account="Счёт")
    await estimates_nightly.nightly(NIGHT)
    async with client(console_app()) as owner:
        reply = await owner.get("/console/api/finance/balance/centered", params={"days": 14, "currency": "USD"})
    result = reply.json()
    days = dict(zip(result["dates"][result["radius"] + 1:], result["partial"]["forecast"], strict=True))  # остаток копилки неизвестен
    assert result["estimates_saved_on"] == "2026-12-31"
    rent = [i for i in days["2027-01-03"]["items"] if i["title"] == "Аренда квартиры"]
    assert [(i["estimate"], i["amount"]) for i in rent] == [(False, "310")]
    food = next(i for i in days["2027-01-03"]["items"] if i["title"] == "Еда")
    assert food["estimate"] and food["amount"] == "10.00" and food["confidence"] == "medium"
    assert days["2027-01-03"]["plan"] == "690" and Decimal(days["2027-01-03"]["center"]) == 660


@pytest.mark.asyncio
async def test_tick_obeys_the_flag_and_backs_off_after_a_failure(monkeypatch):
    calls = []
    times = iter((10, 11, 310))

    async def nightly() -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise OSError
        return True

    monkeypatch.setattr(estimates_nightly, "_next_check", 0)
    monkeypatch.setattr(estimates_nightly, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(times))}))
    monkeypatch.setattr(estimates_nightly, "nightly", nightly)
    monkeypatch.delenv(estimates_nightly.FLAG, raising=False)
    await estimates_nightly.estimates_tick()
    assert calls == []
    monkeypatch.setenv(estimates_nightly.FLAG, "1")
    for _ in range(3):
        await estimates_nightly.estimates_tick()
    assert len(calls) == 2
