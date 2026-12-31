"""Месяц календаря: факт, «На разбор» и прогноз не смешиваются, чтение ничего не пишет. Данные выдуманы."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    calendar_expected,
    calendar_facts,
    calendar_month,
    ledger,
    mono_sync,
    overview,
    scope,
)
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from test_finance import URL, entry
from test_finance_feed import DDL
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

pytestmark = pytest.mark.asyncio
TODAY = date(2026, 12, 20)


@pytest.fixture(autouse=True)
def _day(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setenv("FINANCE_READ", "kv")  # зеркала таблиц в этой базе нет: его сбой писал бы счётчик чтения
    monkeypatch.setattr(ledger, "today", lambda: TODAY)


async def journal(key, **fields):
    record = ledger.Record(**{**entry(day="2026-12-10", payer="self", account_owner="self"), **fields})
    await st.edit(ledger.STORE, key, 0, {**record.clean(), "source": "Fixture"})


async def month(value="2026-12"):
    async with client(console_app()) as c:
        reply = await c.get(URL + "/calendar/month", params={"month": value})
        assert reply.status_code == 200, reply.text
        return reply.json()


async def dump():
    async with get_session() as s:
        return [tuple(r) for r in await s.execute(text("SELECT kind, id, body FROM console_studio_items ORDER BY kind, id"))]


def on(data, day):
    return next(d for d in data["days"] if d["day"] == day)


async def test_empty_month_is_a_full_grid_without_guesses(sqlite_db):
    data = await month("2026-02")
    assert len(data["days"]) == 28 and data["rows"] == data["expected"] == []
    assert data["totals"]["fact"]["out"] == {"by": {}, "usd": None, "unpriced": []}


async def test_facts_review_and_forecast_stay_apart_and_nothing_is_written(sqlite_db):
    for n, day in enumerate(("2026-10-22", "2026-11-22")):
        await journal(f"host-{n}", kind="expense", title="Тестовый хостинг", amount="10", day=day)
    await journal("spent", kind="expense", title="Обед", amount="4")
    await journal("got", kind="income", title="Продажа", amount="9")
    await journal("other", kind="expense", title="Чужое", amount="70", payer="other")
    async with get_session() as db:
        db.add(EventRow(source="gmail", project="personal", account="fixture", source_event_id="m1", triage_status="done",
                        occurred_at=datetime(2026, 12, 10, 3), content_text="Transaction 55 USD"))
    before = await dump()
    data = await month()
    day = on(data, "2026-12-10")
    assert (day["fact"]["out"]["by"], day["fact"]["in"]["by"], day["review"]) == ({"USD": "4"}, {"USD": "9"}, 1)
    assert day["fact"]["out"]["usd"] == "4.00"
    assert {r["title"]: r["state"] for r in data["rows"] if r["id"] in ("spent", "other")} == {"Обед": "fact", "Чужое": "other"}
    [host] = [e for e in data["expected"] if e["day"] == "2026-12-22"]
    assert (host["title"], host["amount"], host["estimate"], host["status"]) == ("Тестовый хостинг", "10", True, "expected")
    assert "списаний примерно раз в месяц подряд 2" in host["basis"] and "22.11.2026" in host["basis"]
    assert on(data, "2026-12-22")["fact"]["out"]["by"] == {}
    assert data["totals"]["expected"]["out"]["by"] == {"USD": "10"}
    assert data["totals"]["fact"]["out"]["by"] == {"USD": "4"} and data["totals"]["review"]["count"] == 1
    assert await dump() == before


async def test_own_plan_replaces_the_forecast_and_an_old_debt_is_overdue(sqlite_db):
    for n, day in enumerate(("2026-10-22", "2026-11-22")):
        await journal(f"host-{n}", kind="expense", title="Тестовый хостинг", amount="10", day=day)
    await journal("plan", kind="bill", title="Тестовый хостинг", amount="11", day="2026-12-23")
    await journal("debt", kind="receivable", title="Долг друга", amount="30", day="2026-11-01")
    data = await month()
    here = [e for e in data["expected"] if e["day"] < "2027"]
    assert [(e["title"], e["status"], e["direction"]) for e in here] == [
        ("Долг друга", "overdue", "in"), ("Тестовый хостинг", "expected", "out")]
    assert here[1]["amount"] == "11" and here[1]["record"]["id"] == "plan"
    january = await month("2027-01")
    assert [(e["title"], e["day"]) for e in january["expected"]] == [("Тестовый хостинг", "2027-01-22")]  # просроченное живёт в текущем месяце


async def paid(category="Зарплата", **fields):
    for n, day in enumerate(("2026-10-10", "2026-11-10", "2026-12-10")):
        await journal(f"pay-{n}", **{"kind": "income", "title": "ACME", "amount": "1000", "day": day, "category": category, **fields})


async def test_salary_is_expected_once(sqlite_db):
    await paid()
    data = await month("2027-01")
    assert [(e["title"], e["kind"], e["amount"]) for e in data["expected"]] == [("ACME", "Зарплата", "1000")]
    assert data["totals"]["expected"]["in"]["by"] == {"USD": "1000"}


@pytest.mark.parametrize("title", ["Зарплата ACME", "Зарплата", "Заработная плата ACME"])
async def test_own_salary_plan_replaces_the_forecast(sqlite_db, title):
    await paid()
    await journal("plan", kind="receivable", title=title, amount="1100", day="2027-01-12")
    data = await month("2027-01")
    assert [(e["title"], e["amount"]) for e in data["expected"]] == [(title, "1100")]
    assert data["totals"]["expected"]["in"]["by"] == {"USD": "1100"}


async def test_plan_of_another_payer_or_a_payment_keeps_the_salary_forecast(sqlite_db):
    await paid()
    await journal("other", kind="receivable", title="Зарплата Луна", amount="5", day="2027-01-12")
    await journal("nanny", kind="bill", title="Зарплата", amount="7", day="2027-01-12")
    totals = (await month("2027-01"))["totals"]["expected"]
    assert totals["in"]["by"] == {"USD": "1005"} and totals["out"]["by"] == {"USD": "7"}


@pytest.mark.parametrize("who", ["payer", "account_owner"])
@pytest.mark.parametrize("kind,title,category,plan,side", [
    ("income", "ACME", "Зарплата", ("receivable", "Зарплата ACME"), "in"),
    ("expense", "Тестовый хостинг", "Хостинг", ("bill", "Тестовый хостинг"), "out")])
async def test_plan_of_another_person_does_not_hide_the_own_forecast(sqlite_db, who, kind, title, category, plan, side):
    await paid(category, kind=kind, title=title)
    await journal("plan", kind=plan[0], title=plan[1], amount="70", day="2027-01-12", **{who: "other"})
    data = await month("2027-01")
    mine = [(e["title"], e["amount"], e["outside"], e["unconfirmed"]) for e in data["expected"] if e["direction"] == side and e["amount"]]
    assert sorted(mine) == sorted([(title, "1000", False, False), (plan[1], "70", True, False)])
    assert data["totals"]["expected"][side]["by"] == {"USD": "1000"}


async def test_transfer_to_self_without_its_other_side_keeps_the_expense(sqlite_db):
    await paid(kind="expense", category="Перевод между своими счетами")
    december = await month("2026-12")
    assert december["totals"]["fact"]["out"]["by"] == {"USD": "1000"}
    january = await month("2027-01")
    assert january["totals"]["expected"]["out"]["by"] == {"USD": "1000"}


@pytest.mark.parametrize("kind,side", [("expense", "out"), ("income", "in")])
@pytest.mark.parametrize("words", ["Перевод между своими счетами", "Перевод себе", "Переказ собі"])
async def test_unpaired_owner_answer_keeps_the_movement(kind, side, words):
    row = {"id": "single", "origin": "statement", "kind": kind, "status": "transfer_hint",
           "movement_day": "2026-12-10", "amount": "25", "currency": "USD", "title": "Операция",
           "account_owner": "self", "txs": [{"id": 1, "counterparty": "", "description": "",
                                              "explanation": words}]}
    assert calendar_facts.state(row) == calendar_facts.FACT
    [movement] = calendar_facts.moves([row], {})
    assert movement.amount == Decimal("25") and movement.direction == side


async def test_paired_transfer_stays_out_of_facts_and_forecast():
    row = {"id": "pair", "origin": "statement", "kind": "transfer", "status": "own_transfer",
           "movement_day": "2026-12-10", "amount": "25", "currency": "USD", "title": "Перевод",
           "target": "Другой свой счёт", "target_amount": "25"}
    assert calendar_facts.state(row) == calendar_facts.OTHER
    assert calendar_facts.moves([row], {}) == []


OBLIGATIONS = (
    "CREATE TABLE fin_obligations (id INTEGER PRIMARY KEY, title TEXT, kind TEXT, direction TEXT, currency TEXT, status TEXT, scope_ref TEXT, schedule TEXT)",
    "CREATE TABLE fin_plan_items (id INTEGER PRIMARY KEY, obligation_id INTEGER, direction TEXT, due_on TEXT, due_text TEXT,"
    " due_latest TEXT, amount NUMERIC, amount_is_estimate BOOLEAN, currency TEXT, status TEXT, tx_id INTEGER)")


async def bank(db, monkeypatch, *payments, title="ACME", kind="debt", linked=False, status="active",
               planned=True, currency="USD"):
    """Обязательство «Мне должны» 100 USD к 10 января и поступления в VND: (получатель, объяснение, сумма, день месяца)."""
    async def refs():
        return {"mono:k1"}

    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    items = {}
    async with db() as s:
        for ddl in (*DDL, *OBLIGATIONS):
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Карта','VND','mono:k1')"))
        await s.execute(text("INSERT INTO fin_obligations VALUES (1,:t,:k,'owed_to_me',:c,:s,'manual:self',NULL)"),
                        {"t": title, "k": kind, "s": status, "c": currency})
        if planned:
            await s.execute(text("INSERT INTO fin_plan_items VALUES (1,1,'owed_to_me','2027-01-10',NULL,NULL,100,0,:c,'planned',NULL)"),
                            {"c": currency})
        n = 0
        for who, said, amount, number in payments:
            for m in ("10", "11", "12"):
                n, day = n + 1, f"2026-{m}-{number:02}"
                items.setdefault(day[:7], {})[f"s{n}"] = {"day": day, "amount": str(amount), "at": 1790000000 + n * 90000}
                await s.execute(text(
                    "INSERT INTO fin_transactions (id, account_id, op_type, at, day, external_hash, amount, currency, counterparty_raw,"
                    " explanation) VALUES (:n,1,'statement',:at,:d,:h,:a,'VND',:w,:e)"),
                    {"n": n, "at": day + " 03:00:00", "d": day, "h": f"mono:s{n}", "a": amount, "w": who, "e": said})
                if linked:
                    await s.execute(text("INSERT INTO fin_plan_items VALUES (:i,1,'owed_to_me',:d,NULL,NULL,100,0,'USD','paid',:n)"),
                                    {"i": n + 1, "d": day, "n": n})
    await st.put(mono_sync.STORE, "self", {"since": 1, "accounts": {"k1": {"account": "Карта", "currency": "VND", "cursor": 0}}})
    for value, found in items.items():
        await st.put(mono_sync.CACHE, f"k1:{value}", {"items": found})


def incoming(data):
    """Прогноз поступлений и итог месяца."""
    return ([(e["title"], e["kind"], e["amount"]) for e in data["expected"] if e["amount"]], data["totals"]["expected"]["in"]["by"])


DEBT = ("ACME", "Обязательство", "100")


@pytest.mark.parametrize(("said", "linked", "title"), [
    (None, True, "Лодка"),  # связь записана в данных, имя не совпадает
    ("Погашение долга", False, "ACME"),  # назначение вместе с именем
    ("Возврат долга", False, "Мне должны: ACME"),
])
async def test_debt_repaid_in_another_currency_is_expected_once(sqlite_db, monkeypatch, said, linked, title):
    await bank(sqlite_db, monkeypatch, ("ACME", said, 2500000, 9), linked=linked, title=title)
    assert incoming(await month("2027-01")) == ([(title, *DEBT[1:])], {"USD": "100"})
    december = await month("2026-12")  # само движение денег остаётся на месте
    assert december["totals"]["fact"]["in"]["by"] == {"VND": "2500000"}


async def test_name_alone_gives_a_doubt_outside_the_totals(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("ACME", None, 2500000, 9), ("Луна", None, 70000, 12))
    data = await month("2027-01")
    assert incoming(data) == ([("ACME", "Неподтверждённая оценка", "2500000"), DEBT, ("Луна", "Регулярный доход", "70000")],
                              {"USD": "100", "VND": "70000"})
    [doubt] = [e for e in data["expected"] if e["unconfirmed"]]
    assert "в итоги не входит" in doubt["basis"] and on(data, doubt["day"])["expected"]["in"]["by"] == {}


async def test_unnamed_debt_payment_is_a_doubt_while_any_debt_is_open(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("Луна", "Погашение долга", 70000, 12))
    assert incoming(await month("2027-01")) == ([DEBT, ("Луна", "Неподтверждённая оценка", "70000")], {"USD": "100"})


async def test_salary_and_other_money_from_one_payer_do_not_mix(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000000, 10), ("ACME", "Дивиденды", 8000000, 20), title="Лодка")
    async with sqlite_db() as s:  # дивиденды нерегулярные: ноябрьские пришли в другой срок
        await s.execute(text("UPDATE fin_transactions SET explanation='Возмещение расходов' WHERE id=5"))
    assert incoming(await month("2027-01")) == ([("ACME", "Зарплата", "9000000"), ("Лодка", *DEBT[1:])],
                                                {"USD": "100", "VND": "9000000"})


async def test_unexplained_money_from_the_employer_is_a_doubt(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000000, 10), ("ACME", None, 8000000, 20), title="Лодка")
    assert (await month("2027-01"))["totals"]["expected"]["in"]["by"] == {"USD": "100", "VND": "9000000"}


@pytest.mark.parametrize("linked", [True, False])
async def test_salary_kept_as_an_obligation_in_another_currency(sqlite_db, monkeypatch, linked):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 2500000, 10), kind="salary", linked=linked)
    entries, total = incoming(await month("2027-01"))
    assert total == {"USD": "100"} and sorted(e[1] for e in entries) == (["Обязательство"] if linked else ["Неподтверждённая оценка", "Обязательство"])


async def test_received_salary_debts_still_give_a_forecast(sqlite_db):
    for m in ("10", "11", "12"):
        await journal(f"r{m}", kind="receivable", title="Зарплата ACME", amount="900", day=f"2026-{m}-10", settled=f"2026-{m}-10")
    assert incoming(await month("2027-01")) == ([("Зарплата ACME", "Зарплата", "900")], {"USD": "900"})


@pytest.mark.parametrize(("status", "kind", "total"), [
    ("active", "Зарплата", {"VND": "9000000"}), ("closed", "Неподтверждённая оценка", {})])
async def test_linked_salary_without_a_coming_payment_is_not_lost(sqlite_db, monkeypatch, status, kind, total):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000000, 10), kind="salary", linked=True, status=status, planned=False)
    assert incoming(await month("2027-01")) == ([("ACME", kind, "9000000")], total)


@pytest.mark.parametrize("category", ["Зарплата", "Дивиденды", "Возмещение расходов", ""])
async def test_unnamed_debt_does_not_silently_hide_other_money(sqlite_db, category):
    await paid(category)
    await journal("plan", kind="receivable", title="ACME", amount="100", day="2027-01-12")
    data = await month("2027-01")
    assert sorted((e["amount"], e["unconfirmed"]) for e in data["expected"] if e["amount"]) == [("100", False), ("1000", True)]
    assert data["totals"]["expected"]["in"]["by"] == {"USD": "100"}


@pytest.mark.parametrize(("said", "kind"), [("Дивиденды", "debt"), ("Возмещение расходов", "debt"), ("Погашение долга", "salary")])
async def test_different_purposes_in_one_currency_both_stay(sqlite_db, monkeypatch, said, kind):
    await bank(sqlite_db, monkeypatch, ("ACME", said, 9000, 12), kind=kind, currency="VND")
    entries, total = incoming(await month("2027-01"))
    assert total == {"VND": "9100"} and len(entries) == 2


async def test_two_salaries_and_one_nameless_plan_are_doubts(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000, 10), ("Луна", "Зарплата", 7000, 11), title="Зарплата", kind="salary",
               currency="VND")
    data = await month("2027-01")
    assert sorted(e["amount"] for e in data["expected"] if e["unconfirmed"]) == ["7000", "9000"]
    assert data["totals"]["expected"]["in"]["by"] == {"VND": "100"}


@pytest.mark.parametrize(("status", "planned"), [("active", False), ("closed", False)])
async def test_linked_repayments_without_a_coming_payment_are_a_doubt(sqlite_db, monkeypatch, status, planned):
    await bank(sqlite_db, monkeypatch, ("ACME", None, 9000, 12), linked=True, status=status, planned=planned)
    assert incoming(await month("2027-01")) == ([("ACME", "Неподтверждённая оценка", "9000")], {})


async def test_partly_explained_series_is_a_doubt_and_is_not_lost(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("ACME", "Дивиденды", 9000, 12), title="Лодка", planned=False)
    async with sqlite_db() as s:
        await s.execute(text("UPDATE fin_transactions SET explanation = NULL WHERE id = 3"))
    assert incoming(await month("2027-01")) == ([("ACME", "Неподтверждённая оценка", "9000")], {})


async def test_debt_of_the_employer_does_not_hide_the_salary(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 2500000, 10))
    assert incoming(await month("2027-01"))[1] == {"USD": "100", "VND": "2500000"}


async def received(title, amount, currency, day=9):
    """Те же три поступления, записанные в журнал полученными «Мне должны»."""
    for m in ("10", "11", "12"):
        when = f"2026-{m}-{day:02}"
        await journal(f"r{m}", kind="receivable", title=title, amount=amount, currency=currency, account="Карта", day=when, settled=when)


@pytest.mark.parametrize("day", [9, 10])
@pytest.mark.parametrize(("amount", "currency"), [("9000", "VND"), ("900", "USD")])
@pytest.mark.parametrize("title", ["Зарплата ACME", "Зарплата", "ACME"])
async def test_salary_in_the_statement_and_in_the_journal_is_counted_once(sqlite_db, monkeypatch, title, amount, currency, day):
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000, 10), title="Лодка", planned=False)
    await received(title, amount, currency, day)
    data = await month("2027-01")
    assert data["totals"]["expected"]["in"]["by"] == {"VND": "9000"}
    assert [(e["amount"], e["currency"]) for e in data["expected"] if e["unconfirmed"]] == [(amount, currency)]


@pytest.mark.parametrize("statement", [True, False])
async def test_nameless_salary_record_of_unexplained_bank_money_is_a_doubt(sqlite_db, monkeypatch, statement):
    await bank(sqlite_db, monkeypatch, *([("ACME", None, 9000, 10)] if statement else []), title="Лодка", planned=False)
    await received("Зарплата", "9000", "VND", 10)
    data = await month("2027-01")
    assert data["totals"]["expected"]["in"]["by"] == {"VND": "9000"}
    assert [e["title"] for e in data["expected"] if e["unconfirmed"]] == (["Зарплата"] if statement else [])


@pytest.mark.parametrize(("accounts", "total"), [
    (("А", "А", "Б", "Б"), "1000"),  # карту сменили в ноябре
    (("А", "", "А", ""), "1000"),  # счёт записан не везде
    (("А", "Б", "А", "А"), "1000"),
    (("А", "А", "А Б", "А Б"), "2000")])  # две зарплаты в одни месяцы
async def test_salary_on_another_account_is_one_salary_unless_months_overlap(sqlite_db, accounts, total):
    for number, names in enumerate(accounts, 9):
        for name in names.split(" "):
            await journal(f"pay-{number}{name}", kind="income", title="ACME", category="Зарплата", amount="1000", account=name,
                          day=f"2026-{number:02}-10")
    for value in ("2027-01", "2027-02"):
        data = await month(value)
        assert data["totals"]["expected"]["in"]["by"] == {"USD": total}
        # Переход не доказан: прежний ряд не пропадает, а стоит под вопросом.
        doubts = [e["basis"] for e in data["expected"] if e["unconfirmed"] and e["day"].startswith(value)]
        assert len(doubts) == (total == "1000") and all("перешла на другой счёт" in d for d in doubts)


WORDS = {"salary": "Зарплата", "debt": "Погашение долга", "dividend": "Дивиденды", "compensation": "Возмещение расходов"}


@pytest.mark.parametrize("same", [True, False], ids=["same", "other-currency"])
@pytest.mark.parametrize("kind", WORDS)
@pytest.mark.parametrize("source", ["statement", "journal", "both", "obligation"])
async def test_money_is_expected_exactly_once(sqlite_db, monkeypatch, source, kind, same):
    """Откуда известны прошлые поступления × за что × валюта плана × чей план: один раз в итогах и ничего не пропало."""
    said = WORDS[kind]
    flows = [] if source == "journal" else [("ACME", said, 9000, 10)]
    linked = source == "obligation"
    await bank(sqlite_db, monkeypatch, *flows, title=f"{said} ACME" if linked else "Лодка", kind=kind if linked else "bill",
               linked=linked, planned=False, currency="VND", status="active" if linked else "closed")
    if source in ("journal", "both"):
        await received(f"{said} ACME", "900", "USD")
    past = "USD" if source == "journal" else "VND"
    amount = {"USD": "900", "VND": "9000"}[past]
    # Погашение по записанной связи без нового срока — только оценка: долг мог закончиться.
    forecast = {} if kind == "debt" and source in ("journal", "obligation") else {past: amount}
    code = past if same else "EUR"

    async def check(total, *plans):
        data = await month("2027-01")
        listed = [(e["amount"], e["currency"], e["outside"]) for e in data["expected"] if e["amount"]]
        assert data["totals"]["expected"]["in"]["by"] == total
        assert all(listed.count(plan) == 1 for plan in plans)
        if total == forecast:
            assert listed.count((amount, past, False)) == 1  # оценка видна, даже когда она под вопросом
        else:  # свой план: то же назначение в той же валюте и погашение долга он заменяет, остальное видно под вопросом
            doubts = [(e["amount"], e["currency"]) for e in data["expected"] if e["unconfirmed"]]
            assert doubts.count((amount, past)) == (0 if same or kind == "debt" else 1)

    await check(forecast)
    plan = {"kind": "receivable", "amount": "100", "currency": code, "day": "2027-01-12"}
    for n, title in enumerate((f"{said} ACME", "ACME")):
        await journal(f"other-{n}", **plan, title=title, payer="other")
    data = await month("2027-01")
    assert sum(e["outside"] for e in data["expected"]) == 2
    await check(forecast)
    await journal("mine", **plan, title=f"{said} ACME")
    await check({code: "100"}, ("100", code, False))
    async with get_session() as s:
        await s.execute(text("DELETE FROM console_studio_items WHERE id = 'mine'"))
        await s.execute(text("INSERT INTO fin_obligations VALUES (2,:t,:k,'owed_to_me',:c,'active','manual:self',NULL)"),
                        {"t": f"{said} ACME" if kind == "dividend" else "ACME", "k": kind, "c": code})  # вида «дивиденды» нет
        await s.execute(text("INSERT INTO fin_plan_items VALUES (99,2,'owed_to_me','2027-01-12',NULL,NULL,100,0,:c,'planned',NULL)"), {"c": code})
        await s.commit()
    await check({code: "100"}, ("100", code, False))


@pytest.mark.parametrize(("fields", "twin"), [
    ({}, "maybe"),
    ({"kind": "income", "title": "ACME", "account": ""}, "maybe"),
    ({"title": "Мне должны"}, "maybe"),
    ({"account": "Наличные", "settled": "2026-12-13"}, "maybe"),
    ({"settled": "2026-12-14"}, None),  # четыре дня
    ({"amount": "8999"}, None),
    ({"currency": "USD"}, None)])
async def test_similar_record_is_named_but_never_subtracted(sqlite_db, monkeypatch, fields, twin):
    """Поступление 9000 VND по выписке 10 декабря и похожая запись журнала без записанной связи."""
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000, 10), title="Лодка", planned=False)
    record = {"kind": "receivable", "title": "Зарплата ACME", "amount": "9000", "currency": "VND", "account": "Карта",
              "day": "2026-12-10", "settled": "2026-12-10", **fields}
    if record["kind"] == "income":
        record["settled"] = None
    await journal("got", **record)
    before = await dump()
    data = await month()
    want = {"VND": Decimal(9000)}
    want[record["currency"]] = want.get(record["currency"], Decimal(0)) + Decimal(record["amount"])
    assert {c: Decimal(v) for c, v in data["totals"]["fact"]["in"]["by"].items()} == want
    assert {r.get("twin") for r in data["rows"]} == {twin}  # пометка у обеих строк
    assert await dump() == before


async def test_second_purchase_in_the_same_shop_is_not_hidden(sqlite_db, monkeypatch):
    await bank(sqlite_db, monkeypatch, ("Кофейня", None, -50, 10), title="Лодка", planned=False)
    await journal("coffee", kind="expense", title="Кофейня", amount="50", currency="VND", account="", day="2026-12-12")
    assert Decimal((await month())["totals"]["fact"]["out"]["by"]["VND"]) == 100


async def test_smaller_salary_on_another_account_does_not_replace_the_main_one(sqlite_db):
    for number, account, amount in ((9, "А", "1000"), (10, "А", "1000"), (11, "Б", "100"), (12, "Б", "100")):
        await journal(f"pay-{number}", kind="income", title="ACME", category="Зарплата", amount=amount, account=account,
                      day=f"2026-{number:02}-10")
    assert (await month("2027-01"))["totals"]["expected"]["in"]["by"] == {"USD": "1100"}


@pytest.mark.parametrize("payments", [1, 2])
async def test_equal_payments_all_stay_and_every_similar_record_is_named(sqlite_db, monkeypatch, payments):
    """Одна или две операции банка и две записи с той же суммой, именем и днём: ни одна сумма не пропадает."""
    await bank(sqlite_db, monkeypatch, *[("ACME", None, 9000, 10)] * payments, title="Лодка", planned=False)
    for key in ("one", "two"):
        await journal(key, kind="income", title="ACME", amount="9000", currency="VND", account="Карта", day="2026-12-10")
    data = await month()
    assert Decimal(data["totals"]["fact"]["in"]["by"]["VND"]) == 9000 * (2 + payments)
    assert [r.get("twin") for r in data["rows"] if r["id"] in ("one", "two")] == ["maybe", "maybe"]


@pytest.mark.parametrize("kind", ["income", "receivable"])
async def test_recorded_link_counts_the_money_once(sqlite_db, monkeypatch, kind):
    """`proof` записи — отпечаток операции банка. Вторая похожая запись без него остаётся отдельной суммой."""
    await bank(sqlite_db, monkeypatch, ("ACME", "Зарплата", 9000, 10), title="Лодка", planned=False)
    record = {**ledger.Record(**{**entry(day="2026-12-10", payer="self", account_owner="self"), "kind": kind, "title": "ACME",
                                 "amount": "9000", "currency": "VND", "account": "Карта",
                                 "settled": "2026-12-10" if kind == "receivable" else None}).clean(), "source": "Fixture"}
    await st.edit(ledger.STORE, "linked", 0, {**record, "proof": "mono:v1:" + overview.statement_key("k1", "s3")})
    data = await month()
    assert {c: Decimal(v) for c, v in data["totals"]["fact"]["in"]["by"].items()} == {"VND": 9000}
    [row] = [r for r in data["rows"] if r["state"] == "fact"]
    assert row["id"] == "linked" and row["statement_verified"] and "twin" not in row
    await st.edit(ledger.STORE, "other", 0, record)
    assert Decimal((await month())["totals"]["fact"]["in"]["by"]["VND"]) == 18000


async def linked_records(sqlite_db, monkeypatch, *records):
    """Операция банка на 9000 VND за 10 декабря и записи журнала с её `proof`."""
    amount = -9000 if records[0].get("kind") == "expense" else 9000
    await bank(sqlite_db, monkeypatch, ("ACME", None, amount, 10), title="Лодка", planned=False)
    proof = "mono:v1:" + overview.statement_key("k1", "s3")
    for n, fields in enumerate(records):
        record = ledger.Record(**{**entry(day="2026-12-10", payer="self", account_owner="self"), "title": "ACME", "amount": "9000",
                                  "currency": "VND", "account": "Карта", **fields})
        await st.edit(ledger.STORE, f"note-{n}", 0, {**record.clean(), "source": "Fixture", "proof": proof})
    data = await month()
    side = "out" if amount < 0 else "in"
    return {c: Decimal(v) for c, v in data["totals"]["fact"][side]["by"].items()}, data["rows"]


@pytest.mark.parametrize("fields", [
    {"kind": "receivable", "settled": "2026-12-10", "payer": "other"},
    {"kind": "receivable", "settled": "2026-12-10", "account_owner": "other"},
    {"kind": "expense", "payer": "other"}, {"kind": "expense", "account_owner": "unknown"}])
async def test_linked_record_of_someone_else_does_not_hide_own_payment(sqlite_db, monkeypatch, fields):
    fact, rows = await linked_records(sqlite_db, monkeypatch, fields)
    assert fact == {"VND": 9000}
    assert [r["origin"] for r in rows if r["state"] == "fact"] == ["statement"] and len(rows) == 2
    assert all(r["conflict"] for r in rows)


@pytest.mark.parametrize("fields", [{"kind": "income"}, {"kind": "expense"}, {"kind": "receivable", "settled": "2026-12-10"}])
async def test_two_records_with_one_link_count_the_money_once(sqlite_db, monkeypatch, fields):
    fact, rows = await linked_records(sqlite_db, monkeypatch, fields, fields)
    assert fact == {"VND": 9000}
    category = "debt_in" if fields["kind"] == "receivable" else fields["kind"]
    assert {k: sums for k, sums in calendar_facts.activity(rows).items() if sums} == {category: fact}
    assert {r["id"]: (r["state"], r.get("copy")) for r in rows} == {"note-0": ("fact", None), "note-1": ("other", True)}
    assert not any("twin" in r for r in rows)


async def test_foreign_record_with_the_same_link_changes_nothing(sqlite_db, monkeypatch):
    own = {"kind": "income"}
    fact, rows = await linked_records(sqlite_db, monkeypatch, {**own, "payer": "other"}, own)
    assert fact == {"VND": 9000} and [r["id"] for r in rows if r["state"] == "fact"] == ["note-1"]


async def test_unknown_rate_keeps_the_exact_sum(sqlite_db):
    await journal("spent", kind="expense", currency="VND", amount="50000")
    day = on(await month(), "2026-12-10")
    assert day["fact"]["out"] == {"by": {"VND": "50000"}, "usd": None, "unpriced": ["VND"]}


async def test_feed_names_the_statement_row_and_adds_the_missing_one(sqlite_db, monkeypatch):
    async def refs():
        return {"mono:k1"}

    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await st.put(mono_sync.STORE, "self", {"since": 1, "accounts": {"k1": {"account": "Карта", "currency": "UAH", "cursor": 0}}})
    await st.put(mono_sync.CACHE, "k1:2026-12", {"items": {"s1": {"day": "2026-12-10", "amount": "-25", "at": 1765335600}}})
    async with sqlite_db() as s:
        for ddl in DDL:
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Карта','UAH','mono:k1')"))
        for n, key, who in ((1, "mono:s1", "Кафе Луна"), (2, "mono:gone", "Лавка")):
            await s.execute(text("INSERT INTO fin_transactions (id, account_id, op_type, at, day, external_hash, amount, currency,"
                                 " counterparty_raw) VALUES (:n,1,'statement','2026-12-10 03:00:00','2026-12-10',:k,-25,'UAH',:w)"),
                            {"n": n, "k": key, "w": who})
    async with client(console_app()) as c:
        items = (await c.get(URL + "/overview")).json()["items"]
    assert sorted((r["title"], r["origin"]) for r in items) == [("Кафе Луна", "statement"), ("Лавка", "feed")]
    assert all(len(r["txs"]) == 1 and "keys" not in r for r in items)
    assert len({r["account_id"] for r in items}) == 1  # один счёт в отборе
    day = on(await month(), "2026-12-10")
    assert day["fact"]["out"]["by"] == {"UAH": "25"}  # строка только из ленты в суммы не входит


@pytest.mark.parametrize("value", ["2026-12", "2026-09"])
async def test_day_sums_match_the_listed_rows_beyond_one_history_page(sqlite_db, value):
    async with st.atomic():
        for n in range(620):
            await journal(f"n{n}", kind="expense", title=f"Покупка {n}", amount="1", day=f"2026-12-{n % 20 + 1:02}")
        for n in range(3):
            await journal(f"old{n}", kind="income", title=f"Давняя {n}", amount="5", day="2026-09-07")
    data = await month(value)
    assert len(data["rows"]) == (620 if value == "2026-12" else 3)
    for day in data["days"]:
        listed = [r for r in data["rows"] if r["movement_day"] == day["day"]]
        assert day["count"] == len(listed)
        for side, kind in (("out", "expense"), ("in", "income")):
            total = sum(Decimal(r["amount"]) for r in listed if r["state"] == "fact" and r["kind"] == kind)
            assert Decimal(day["fact"][side]["by"].get("USD", "0")) == total


async def test_only_confirmed_personal_movements_are_counted():
    def op(kind, amount, origin="ledger", **kw):
        return {"id": f"{origin}-{kind}-{amount}", "movement_day": "2026-12-10", "kind": kind, "amount": amount,
                "currency": kw.pop("currency", "USD"), "origin": origin, **kw}

    counted = [op("income", "100"), op("expense", "30"), op("bill", "20", settled="2026-12-10"), op("income", "50000", currency="VND"),
               op("expense", "2.50", "statement", status="bank", account_owner="self"),
               op("expense", "7", "statement", status="transfer_hint")]  # перевод без пары — расход, пока вторая сторона не нашлась
    shown = [op("income", "5", "statement", status="hold"),
             op("expense", "9", "statement", status="bank", outside_owner=True, account_owner="other"),
             op("expense", "11", "candidate"), op("deposit_charge", "13", "deposit"), op("transfer", "17"),
             op("income", "40", payer="other"), op("expense", "3", "feed")]
    rows = calendar_facts.month_rows([*counted, *shown, {**op("income", "1"), "movement_day": "2027-01-01"}], [], "2026-12")
    assert len(rows) == len(counted) + len(shown)
    assert calendar_facts.totals(rows, "fact") == {"in": {"USD": 100, "VND": 50000}, "out": {"USD": Decimal("59.50")}}


async def test_cashflow_breakdown_separates_debts_refunds_and_income_without_writes(sqlite_db):
    await journal("salary", kind="income", amount="100", currency="USD")
    await journal("expense", kind="expense", amount="20", currency="USD")
    await journal("refund", kind="refund", amount="5", currency="USD")
    await journal("lent", kind="receivable", amount="2000000", currency="VND",
                  day="2026-12-01", settled="2026-12-15")
    await journal("borrowed", kind="payable", amount="70", currency="UAH",
                  day="2026-12-01", settled="2026-12-16")
    await journal("own", kind="transfer", amount="390", currency="UAH", account="Карта", target="Копилка")
    await journal("foreign", kind="receivable", amount="1000", currency="USD",
                  settled="2026-12-15", payer="other")
    await journal("planned", kind="receivable", amount="3000000", currency="VND", day="2026-12-25")
    before = await dump()
    data = await month()
    activity = data["totals"]["activity"]
    assert {name: value["by"] for name, value in activity.items()} == {
        "income": {"USD": "100"}, "expense": {"USD": "20"}, "refund": {"USD": "5"},
        "debt_in": {"VND": "2000000"}, "debt_out": {"UAH": "70"},
    }
    assert data["totals"]["fact"]["in"]["by"] == {"USD": "105", "VND": "2000000"}
    assert data["totals"]["fact"]["out"]["by"] == {"UAH": "70", "USD": "20"}
    assert on(data, "2026-12-01")["fact"]["in"]["by"] == {}
    assert on(data, "2026-12-15")["activity"]["debt_in"]["by"] == {"VND": "2000000"}
    assert on(data, "2026-12-16")["activity"]["debt_out"]["by"] == {"UAH": "70"}
    for bucket, total in activity.items():
        daily = {}
        for day in data["days"]:
            for currency, amount in day["activity"][bucket]["by"].items():
                daily[currency] = daily.get(currency, Decimal(0)) + Decimal(amount)
        assert daily == {currency: Decimal(amount) for currency, amount in total["by"].items()}
    records = await st.rows(ledger.STORE)
    summary = ledger.dashboard(records, "2026-12")["summaries"]
    assert Decimal(summary["USD"]["income"]) == Decimal(activity["income"]["by"]["USD"])
    assert Decimal(summary["USD"]["expense"]) == (
        Decimal(activity["expense"]["by"]["USD"]) - Decimal(activity["refund"]["by"]["USD"])
    )
    assert Decimal(summary["VND"]["receivable"]) == Decimal(activity["debt_in"]["by"]["VND"])
    assert Decimal(summary["UAH"]["payable"]) == Decimal(activity["debt_out"]["by"]["UAH"])
    assert await dump() == before


async def test_irregular_weekly_windows_are_estimates_and_leave_actuals_unchanged(sqlite_db) -> None:
    monday = TODAY - timedelta(days=TODAY.weekday())
    for number in range(1, 15):
        await journal(f"variable-{number}", kind="expense", title=f"Лавка {number}",
                      category="Продукты", account="Карта", amount="70",
                      day=(monday - timedelta(weeks=number)).isoformat())
    before = await dump()
    book = (await overview.read(limit=None, named=True))["items"]
    baseline = await calendar_expected.read(await st.rows(ledger.STORE), calendar_facts.moves(book, {}), "2027-01")
    assert baseline == []
    january = await calendar_month.read("2027-01")
    estimates = january["expected"]
    assert estimates and all(e["classification"] == "irregular" for e in estimates)
    assert january["totals"]["expected"]["out"]["by"] == {"USD": "310.00"}
    assert january["totals"]["fact"]["out"]["by"] == {}
    assert all(d["fact"]["out"]["by"] == {} for d in january["days"])
    assert all(d["expected"]["out"]["by"] == {"USD": "10.00"} for d in january["days"])
    assert all(len(d["entries"]) == d["awaited"] == 1 for d in january["days"])
    assert all(d["entries"][0]["window_day"] for d in january["days"])
    assert sum(Decimal(d["expected"]["out"]["by"]["USD"]) for d in january["days"]) == Decimal("310.00")
    past = await calendar_month.read("2026-11")
    assert past["expected"] == []
    assert past["totals"]["fact"]["out"]["by"] == {"USD": "350"}
    assert await dump() == before


async def test_irregular_journal_plan_uses_the_same_account_identity(sqlite_db) -> None:
    monday = TODAY - timedelta(days=TODAY.weekday())
    for number in range(1, 15):
        await journal(f"variable-{number}", kind="expense", title=f"Лавка {number}",
                      category="Продукты", account="Карта", amount="70",
                      day=(monday - timedelta(weeks=number)).isoformat())
    await journal("food-plan", kind="bill", title="Закупки", category="Продукты",
                  account="Карта", amount="100", day="2027-01-15")
    before = await dump()
    data = await calendar_month.read("2027-01")
    [plan] = data["expected"]
    assert plan["record"]["id"] == "food-plan" and plan["account_id"]
    assert "account_id" not in plan["record"]
    assert data["totals"]["expected"]["out"]["by"] == {"USD": "100"}
    assert await dump() == before
