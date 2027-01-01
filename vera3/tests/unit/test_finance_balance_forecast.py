"""The centered chart uses only synthetic balances and already-derived calendar entries."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    balance_forecast,
    balances,
    calendar_expected,
    dividend_forecast,
    ledger,
)
from dashboard.console.finance import overview as finance_overview
from dashboard.console.finance.account_identity import account_id
from dashboard.console.studio_team import state as st
from test_finance_calendar_month import dump, journal

TODAY = date(2026, 12, 31)
RATES = {"USD": {"rate": "1", "gap": False}, "EUR": {"rate": None, "gap": True}}


def account(key, name, source="Журнал", currency="USD", values=("10", "12", "20")):
    option = {"id": key, "name": name, "source": source, "currency": currency, "owner": "self"}
    points = {"account": name, "values": values, "excluded": False, "estimated": [False] * len(values)}
    return option, points


def overview(*accounts, items=()):
    currencies = {}
    for option, points in accounts:
        currencies.setdefault(option["currency"], {"accounts": []})["accounts"].append(points)
    return {"account_options": [option for option, _ in accounts], "items": list(items),
            "balances": {"days": ["2026-12-29", "2026-12-30", "2026-12-31"], "currencies": currencies}}


def payment(title, **kw):
    return {"title": title, "kind": "План", "account_id": "a", "amount": "6", "min": None, "max": None,
            "currency": "USD", "day": "2027-01-02", "status": "expected", "outside": False,
            "unconfirmed": False, "estimate": False, "direction": "out", **kw}


def shown(items):
    return [(i["kind"], i["title"], i["estimate"]) for i in items]


def chart(data, entries=(), **kwargs):
    return balance_forecast.build(data, list(entries), TODAY, 2, rate_details=kwargs.pop("rate_details", RATES),
                                  currency=kwargs.pop("currency", "ALL"), **kwargs)


def test_centered_day_uses_confirmed_balance_then_a_range_and_no_unplaced_or_floating_money():
    data = overview(account("a", "Счёт A"))
    result = chart(data, [
        payment("Подтверждённый план"),
        payment("Историческая серия", amount="4", min="2", max="8", estimate=True,
                due_start="2027-01-01", due_end="2027-01-02"),
        payment("Долг с плавающим сроком", floating=True),
        payment("Неизвестный счёт", account_id=None),
        payment("Нет даты и суммы", amount=None),
        payment("Возможно, оплачено", unconfirmed=True),
    ])
    assert result["dates"] == ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"]
    assert result["actual"] == ["10", "12", "20"]
    assert [(p["low"], p["center"], p["high"]) for p in result["forecast"]] == [("12", "20", "20"), ("6", "10", "12")]
    assert shown(result["forecast"][0]["items"]) == [("План", "Историческая серия", True)]
    assert [p["plan"] for p in result["forecast"]] == ["20", "14"]
    assert result["coverage"] == {"selected": 1, "anchored": 1, "planned": 1, "estimated": 1,
                                  "incoming": 0, "loose_counted": 0, "unmodelled": 3, "unassigned": 1,
                                  "ambiguous": 0, "missing_rates": [],
                                  "approximate_rates": [], "stale_rates": []}


def test_source_and_account_intersection_reaggregates_without_using_another_accounts_payments():
    result = chart(overview(account("a", "Белый", "Mono"), account("b", "Чёрный", "Журнал")),
                   [payment("Только A"), payment("Только B", account_id="b", amount="3")],
                   sources=frozenset({"Журнал"}), account_ids=frozenset({"a", "b"}))
    assert result["actual"][-1] == "20"
    assert result["forecast"][-1]["center"] == "17"
    assert shown(result["forecast"][-1]["items"]) == [("План", "Только B", False)]


def test_partial_balance_keeps_a_fixed_group_and_subtracts_every_known_movement():
    known = account("a", "Счёт A", values=(None, "12", "20"))
    unknown = account("b", "Счёт B", values=("50", None, None))
    data = overview(known, unknown)
    entries = [payment("План A"), payment("План B", account_id="b", amount="100")]
    result = chart(data, entries)
    assert result["actual"] == [None, None, None]
    assert [point["center"] for point in result["forecast"]] == [None, None]
    assert [a["id"] for a in result["accounts"]] == ["a", "b"]
    part = result["partial"]
    assert part["count"] == 2 and part["carried"] == 1 and part["oldest_carried"] == "2026-12-29"
    assert part["actual"] == [None, None, None] and part["anchor"] == "70"
    assert [point["center"] for point in part["forecast"]] == ["70", "-36"]
    assert shown(part["forecast"][-1]["items"]) == [("План", "План A", False), ("План", "План B", False)]
    assert part["without_balance"] == 0
    assert result["forecast_scope"] == "partial" and result["coverage"]["planned"] == 2

    selected = chart(data, entries, account_ids=frozenset({"a"}))
    assert selected["actual"] == [None, "12", "20"]
    assert [point["center"] for point in selected["forecast"]] == ["20", "14"] and selected["partial"] is None


def test_history_as_of_has_causal_pre_window_observations_and_keeps_exact_and_forecast_unchanged():
    first, second = TODAY - timedelta(days=2), TODAY - timedelta(days=1)
    days = [first, second, TODAY]
    # BIDV snapshots are exact only on the actual observed day. Pre-window value
    # can seed past estimates, but the newer observation cannot leak backwards.
    a = balances.AccountDays("BIDV", closing={first-timedelta(days=2): Decimal("100"), TODAY: Decimal("90")})
    b = balances.AccountDays("Other", closing={second: Decimal("20")})
    assert a.series(days, False, True, latest=True)["confirmed_as_of"] == [
        {"value": "100", "day": "2026-12-27"}, {"value": "100", "day": "2026-12-27"},
        {"value": "90", "day": "2026-12-31"}]
    data = overview((account("a", "BIDV")[0], a.series(days, False, True, latest=True)),
                    (account("b", "Other")[0], b.series(days, False, True, latest=True)),
                    account("e", "No FX", currency="EUR", values=("1000", "1000", "1000")),
                    account("u", "Never observed", values=(None, None, None)))
    result = chart(data, [payment("Future")])
    assert result["actual"] == [None, None, None]
    assert result["partial"]["actual"] == [None, None, None]
    assert result["partial"]["anchor"] == "110" and result["partial"]["forecast"][-1]["center"] == "104"
    assert result["history_as_of"] == [
        {"amount": "100", "count": 1, "carried": 1, "oldest_carried": "2026-12-27"},
        {"amount": "120", "count": 2, "carried": 1, "oldest_carried": "2026-12-27"},
        {"amount": "110", "count": 2, "carried": 1, "oldest_carried": "2026-12-30"}]
    filtered = chart(data, account_ids=frozenset({"b"}))
    assert filtered["history_as_of"][0]["amount"] is None  # no future backfill
    assert filtered["history_as_of"][1]["amount"] == "20"


def test_partial_forecast_counts_unidentified_accounts_only_without_filters_and_skips_missing_rates():
    data = overview(account("a", "Счёт A"), account("b", "Счёт B", values=(None, None, None)),
                    account("e", "Евро", currency="EUR", values=(None, None, None)))
    entries = [payment("Неизвестный счёт", account_id=None, amount="5"),
               payment("Нет курса", account_id="e", currency="EUR", amount="7")]
    result = chart(data, entries)
    part = result["partial"]
    assert part["actual"][-1] == "20" and part["forecast"][-1]["center"] == "15"
    assert part["without_balance"] == 1
    assert result["coverage"]["planned"] == 1 and result["coverage"]["loose_counted"] == 1
    selected = chart(data, entries, account_ids=frozenset({"a", "b"}))
    filtered = selected["partial"]
    assert filtered["forecast"][-1]["center"] == "20" and filtered["without_balance"] == 0
    assert selected["coverage"]["planned"] == selected["coverage"]["loose_counted"] == 0


def test_no_balance_or_missing_fx_cannot_turn_into_zero_and_same_name_accounts_are_not_merged():
    a, pa = account("a", "Счёт", "Mono")
    b, pb = account("b", "Счёт", "Журнал")
    c, pc = account("c", "Другой", "Журнал", "EUR")
    result = chart(overview((a, pa), (b, pb), (c, pc)), [payment("A"), payment("B", account_id="b")])
    assert result["actual"] == [None] * 3
    assert result["coverage"]["anchored"] == 1
    assert result["coverage"]["ambiguous"] == 2
    assert result["coverage"]["missing_rates"] == ["EUR"]
    assert result["partial"] is None
    assert result["forecast"][-1]["center"] is None
    assert chart(overview((c, pc)), currency="EUR")["actual"][-1] == "20"


def test_as_of_anchor_is_not_a_current_fact_and_only_priced_displayed_rows_count():
    data = overview(account("a", "Старый счёт", values=("30", None, None)),
                    account("b", "Нет остатка", values=(None, None, None)),
                    account("e", "Нет курса", currency="EUR", values=("10", None, None)))
    result = chart(data, [payment("Оплата", account_id="b", amount="5"),
                          payment("Поступление", account_id=None, amount="7", direction="in"),
                          payment("Нет курса", currency="EUR", account_id="e", amount="100")])
    assert result["actual"][-1] is None
    assert result["partial"]["anchor"] == "30" and result["partial"]["actual"][-1] is None
    assert result["partial"]["count"] == 1 and result["partial"]["carried"] == 1
    assert result["partial"]["forecast"][-1]["center"] == "32"
    assert result["coverage"]["planned"] == 2 and result["coverage"]["incoming"] == 1
    assert result["coverage"]["loose_counted"] == 1 and result["coverage"]["missing_rates"] == ["EUR"]
    empty = chart(overview(account("a", "Нет остатка", values=(None, None, None))), [payment("План")])
    assert empty["forecast_scope"] == "none" and empty["coverage"]["planned"] == 0


def test_confirmed_reference_dividends_are_low_confidence_not_a_duplicate_or_guessed_payment():
    def payout(month, amount):
        return {"origin": "deposit", "kind": "dividend", "poster_direction": "income",
                "status": "reference", "account_owner": "self", "currency": "USD",
                "amount": amount, "movement_day": f"2026-{month}-10"}
    today = date(2027, 1, 1)
    # Positive evidenced months with gaps: March, July, December, never zero-fill the rest.
    rows = [payout("03", "20"), payout("07", "30"), payout("12", "40")]
    estimate, = dividend_forecast.read(rows, [], ["2027-01"], today)
    assert (estimate["amount"], estimate["min"], estimate["max"]) == ("30", "0", "40")
    assert estimate["due_start"] == "2027-01-02" and estimate["due_end"] == "2027-01-31"
    assert estimate["confidence"] == "low" and estimate["account_id"] is None
    assert estimate["evidence_months"] == 3 and estimate["latest_evidence_month"] == "2026-12"
    assert "3 из 12" in estimate["basis"] and "не ноль" in estimate["basis"]
    assert not dividend_forecast.read([*rows, {"origin": "ledger", "kind": "income",
        "amount": "30", "currency": "USD", "movement_day": "2026-07-11"}], [], ["2027-01"], today)
    unknown = {**rows[0], "poster_direction": "unknown"}
    assert not dividend_forecast.read([unknown, *rows[1:]], [], ["2027-01"], today)
    assert dividend_forecast.unresolved([unknown, *rows[1:]]) == 1
    assert not dividend_forecast.read([payout("02", "20"), payout("07", "30"), payout("09", "40")],
                                      [], ["2027-01"], today)  # too old
    assert not dividend_forecast.read(rows, [{"direction": "in", "title": "Дивиденды",
        "currency": "USD", "day": "2027-01-03"}], ["2027-01"], today)
    assert not dividend_forecast.read([*rows, {"origin": "ledger", "kind": "income", "title": "Дивиденды",
        "amount": "50", "currency": "USD", "movement_day": "2027-01-01"}], [], ["2027-01"], today)
    assert not dividend_forecast.read([*rows, {**unknown, "movement_day": "2027-01-01"}], [], ["2027-01"], today)
    # A still-current history month is not a completed sample, even at month end.
    assert not dividend_forecast.read(rows, [], ["2027-01"], TODAY)


def test_idle_zero_is_hidden_and_zero_with_forecast_is_retained():
    data = overview(account("a", "Был расход", values=("0", "0", "0")), account("b", "Нет движения", values=("0", "0", "0")))
    result = chart(data, [payment("Известное списание")])
    assert [a["id"] for a in result["accounts"]] == ["a"]
    assert result["forecast"][-1]["center"] == "-6"


def test_unconfirmed_peg_is_a_gap_and_a_stale_real_quote_is_named():
    data = overview(account("t", "USDT", currency="USDT"), account("e", "Евро", currency="EUR"))
    rates = {"USDT": {"rate": "1", "approximate": True, "gap": False},
             "EUR": {"rate": "2", "stale": True, "gap": False, "quoted_at": "2026-12-29T12:00:00Z"}}
    result = chart(data, rate_details=rates)
    coverage = result["coverage"]
    assert result["actual"][-1] is None
    assert coverage["approximate_rates"] == ["USDT"] and coverage["missing_rates"] == []
    assert result["partial"]["actual"][-1] == "40" and result["partial"]["count"] == 1
    assert coverage["stale_rates"] == [{"currency": "EUR", "quoted_at": "2026-12-29T12:00:00Z"}]
    assert chart(data, account_ids=frozenset({"e"}), rate_details=rates)["actual"][-1] == "40"
    assert chart(data, currency="USDT", rate_details=rates)["actual"][-1] == "20"


def test_known_balance_without_plans_continues_flat_and_names_no_plan():
    row = {"movement_day": "2026-12-30", "account_id": "a", "origin": "ledger", "kind": "expense",
           "amount": "4", "currency": "USD"}
    result = chart(overview(account("a", "Счёт", values=("0", "0", "0")), items=[row]))
    assert [a["id"] for a in result["accounts"]] == ["a"]
    assert result["actual"][-1] == "0" and result["forecast"][-1]["center"] == "0"
    assert result["forecast"][-1]["plan"] is None and result["forecast"][-1]["items"] == []
    assert result["coverage"]["planned"] == result["coverage"]["estimated"] == 0


@pytest.mark.parametrize("amount,expected", [("7", ["18.25", "16.50"]), ("8.01", ["17.99", "15.99"])])
def test_weekly_amount_is_accumulated_only_as_daily_projection(amount, expected):
    # The synthetic estimate already represents a partial window in this calendar month.
    item = payment("По истории", key="window", amount=amount, min=amount, max=amount, estimate=True,
                   day="2027-01-01", window_start="2027-01-01", window_end="2027-01-04")
    result = chart(overview(account("a", "Счёт")), [item])
    assert [p["center"] for p in result["forecast"]] == expected


@pytest.mark.asyncio
async def test_centered_route_is_owner_read_only_and_forwards_repeated_filters(sqlite_db, monkeypatch):
    args = []

    async def read(*filters):
        args.append(filters)
        return {"today": TODAY.isoformat()}

    monkeypatch.setattr(balance_forecast, "read", read)
    app = console_app()
    url = "/console/api/finance/balance/centered"
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(url)).status_code == 401
    async with client(app) as owner:
        parameters = {"days": 7, "currency": "USD", "source": ["Mono", "Журнал"], "account": ["a", "b"]}
        assert (await owner.get(url, params=parameters)).json() == {"today": TODAY.isoformat()}
        assert (await owner.get(url, params={"days": 31})).status_code == 422
    assert args == [(7, "USD", frozenset({"Mono", "Журнал"}), frozenset({"a", "b"}))]


@pytest.mark.asyncio
async def test_read_route_composes_synthetic_calendar_and_ledger_without_writing(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    await journal("opening", kind="opening", title="Остаток", amount="100", day="2026-12-31", account="Счёт")
    await journal("plan", kind="bill", title="Аренда", amount="20", day="2027-01-01", account="Счёт")
    before = await dump()
    async with client(console_app()) as owner:
        response = await owner.get("/console/api/finance/balance/centered", params={"days": 1, "currency": "USD"})
    assert response.status_code == 200
    result = response.json()
    assert result["dates"] == ["2026-12-30", "2026-12-31", "2027-01-01"]
    assert result["actual"] == [None, "100"]
    assert result["forecast"][0]["center"] == "80"
    assert shown(result["forecast"][0]["items"]) == [("Платёж по плану", "Аренда", False)]
    assert result["estimates_saved_on"] is None
    assert await dump() == before


@pytest.mark.asyncio
async def test_old_confirmed_nonzero_account_stays_visible_as_unavailable_in_short_period(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    await journal("old", kind="opening", title="Старый остаток", amount="50", day="2026-10-01", account="Старый счёт")
    await journal("current", kind="opening", title="Сегодняшний остаток", amount="100", day="2026-12-31", account="Текущий счёт")
    await journal("plan", kind="bill", title="Запланированное списание", amount="20", day="2027-01-01", account="Текущий счёт")
    async with client(console_app()) as owner:
        response = await owner.get("/console/api/finance/balance/centered", params={"days": 7, "currency": "USD"})
    assert response.status_code == 200
    result = response.json()
    assert {a["name"] for a in result["accounts"]} == {"Старый счёт", "Текущий счёт"}
    assert (result["coverage"]["anchored"], result["coverage"]["selected"]) == (1, 2)
    assert result["actual"][-1] is None and result["forecast"][0]["center"] is None
    assert result["partial"]["anchor"] == "150" and result["partial"]["carried"] == 1
    assert result["partial"]["oldest_carried"] == "2026-10-01"
    assert result["partial"]["actual"][-1] is None
    assert result["partial"]["forecast"][0]["center"] == "130"


@pytest.mark.asyncio
async def test_manual_snapshot_id_survives_first_operation_on_same_account(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    await st.edit(balances.STORE, "USD", 0, {"snapshots": [{"day": TODAY.isoformat(), "account": "Мой счёт", "balance": "100"}]})
    url = "/console/api/finance/balance/centered"
    params = {"days": 7, "currency": "USD"}
    async with client(console_app()) as owner:
        before = (await owner.get(url, params=params)).json()
        key = before["accounts"][0]["id"]
        assert key == finance_overview.account_id("ledger", "self:USD:мой счёт")
        await journal("first-expense", kind="expense", title="Тест", amount="10", day="2026-12-31", account="Мой счёт")
        after = (await owner.get(url, params={**params, "account": key})).json()
    assert len(after["accounts"]) == 1 and after["accounts"][0]["id"] == key
    assert after["account_filter"] == [key] and after["coverage"]["selected"] == 1
    assert after["actual"][-1] == "100"


def test_legacy_filter_resolves_one_owned_provider_account_but_cannot_join_two():
    alias = finance_overview.account_id("ledger", "self:USD:счёт")
    one = account("a", "Счёт", "Mono")
    mixed = account("b", "Счёт", "Журнал")
    resolved = chart(overview(one), account_ids=frozenset({alias}))
    assert resolved["actual"][-1] == "20" and resolved["account_filter"] == ["a"]
    ambiguous = chart(overview(one, mixed), account_ids=frozenset({alias}))
    assert ambiguous["actual"][-1] is None and ambiguous["coverage"]["selected"] == 0
    assert ambiguous["account_filter"] == [alias]


@pytest.mark.asyncio
async def test_posted_ledger_keys_remain_two_balances_and_refuse_an_ambiguous_snapshot(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    amounts = [("opening-a", "opening", "100", "test-a", "2026-12-31"),
               ("opening-b", "opening", "200", "test-b", "2026-12-31"),
               ("movement-a", "expense", "10", "test-a", "2026-12-31"),
               ("movement-b", "expense", "20", "test-b", "2026-12-31"),
               ("future-a", "bill", "5", "test-a", "2027-01-01")]
    for row_id, kind, amount, key, due in amounts:
        await journal(row_id, kind=kind, title=row_id, amount=amount, day=due, account="Одинаковое имя")
        record = await st.find(ledger.STORE, row_id)
        await st.edit(ledger.STORE, row_id, record["rev"], {**record, "account_key": key})
    await st.edit(balances.STORE, "USD", 0, {"snapshots": [
        {"day": TODAY.isoformat(), "account": "Одинаковое имя", "balance": "999"},
    ]})

    uid_a = account_id("ledger-key", "self:USD:test-a")
    uid_b = account_id("ledger-key", "self:USD:test-b")
    posted = ledger.posted(await st.rows(ledger.STORE), TODAY.isoformat())
    assert {row["id"]: row["account_key"] for row in posted} == {"movement-a": "test-a", "movement-b": "test-b"}
    assert {o["id"] for o in finance_overview.account_options(posted)} == {uid_a, uid_b}

    url = "/console/api/finance/balance/centered"
    params = {"days": 1, "currency": "USD"}
    async with client(console_app()) as owner:
        complete = (await owner.get(url, params=params)).json()
        a = (await owner.get(url, params={**params, "account": uid_a})).json()
        b = (await owner.get(url, params={**params, "account": uid_b})).json()
    assert {o["id"] for o in complete["accounts"]} == {uid_a, uid_b}
    assert complete["actual"][-1] == "270" and complete["coverage"]["ambiguous"] == 2
    assert complete["forecast"][0]["center"] == "265"
    assert a["actual"][-1] == "90" and a["forecast"][0]["center"] == "85"
    assert b["actual"][-1] == "180" and b["coverage"]["planned"] == 0


@pytest.mark.asyncio
async def test_snapshot_only_provider_identity_blocks_manual_overwrite_for_the_same_label(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    name = "Одно название"
    await journal("opening-local", kind="opening", title="Локальный остаток", amount="100",
                  day="2026-12-31", account=name)
    local = await st.find(ledger.STORE, "opening-local")
    await st.edit(ledger.STORE, "opening-local", local["rev"], {**local, "account_key": "fixture-local"})
    await journal("plan-unassigned", kind="bill", title="План без ключа", amount="9", day="2027-01-01", account=name)
    await st.edit(balances.STORE, "USD", 0, {"snapshots": [
        {"day": TODAY.isoformat(), "account": name, "balance": "999"},
        {"day": TODAY.isoformat(), "account": name, "balance": "200", "mono": "fixture-mono"},
    ]})
    url = "/console/api/finance/balance/centered"
    params = {"days": 1, "currency": "USD"}
    async with client(console_app()) as owner:
        total = (await owner.get(url, params=params)).json()
        local_only = (await owner.get(url, params={**params, "source": "Журнал"})).json()
        mono_only = (await owner.get(url, params={**params, "source": "Mono"})).json()
    expected = {("Журнал", account_id("ledger-key", "self:USD:fixture-local")),
                ("Mono", account_id("mono", "fixture-mono"))}
    assert {(a["source"], a["id"]) for a in total["accounts"]} == expected
    assert total["actual"][-1] == "300" and total["coverage"]["ambiguous"] == 2
    assert total["coverage"]["unassigned"] == 1 and total["coverage"]["planned"] == 0
    assert local_only["actual"][-1] == "100" and mono_only["actual"][-1] == "200"


def test_explicitly_unresolved_plan_does_not_fall_back_to_a_single_plotted_account():
    data = overview(account("a", "Счёт A"))
    item = payment("План", account_id=None, record={"account": "Счёт A"})
    unresolved = chart(data, [item])
    assert unresolved["coverage"]["unassigned"] == 1 and unresolved["forecast"][-1]["center"] == "20"
    del item["account_id"]
    legacy = chart(data, [item])
    assert legacy["coverage"]["planned"] == 1 and legacy["forecast"][-1]["center"] == "14"


def test_graph_shows_the_center_desktop_hover_mobile_touch_and_keyboard_detail():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the balance graph rendering check")
    component = Path("services/dashboard/src/dashboard/console/static/js/views/finance-centered.js").resolve().as_uri()
    script = r"""
import assert from 'node:assert/strict';
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.attrs={}; this.style={setProperty(){}}; this.hidden=false; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=children; this.textContent=''; }
  setAttribute(key,v) { this.attrs[key]=String(v); }
  getBoundingClientRect() { return {left:0,width:400}; }
}
globalThis.document = {documentElement:{dataset:{controls:"ready"}},createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag)};
const {centeredBalance} = await import(process.argv[1]);
const {portfolio} = await import(new URL("finance-portfolio.js", process.argv[1]));
const calls=[];
const state={};
let usePartial=false, history=false, changedScope=false;
const read=async (url,body)=>{
  calls.push(url);
  if(url==='/balances/selection') assert.equal(body.month,'2026-12');
  const payload={today:'2026-12-31',radius:1,dates:['2026-12-30','2026-12-31','2027-01-01'],
    actual:['90','100'],actual_coverage:[1,1],forecast:[{low:'92',center:'94',high:'97',plan:'95',items:[{kind:'План',title:'Тест'},{kind:'Нерегулярные расходы',title:'Еда',estimate:true,direction:'out',currency:'USD',amount:'3',min:'2',max:'5',confidence:'medium'}],item_count:2}],
    accounts:[{id:'a',name:'Счёт A',source:'Журнал',currency:'USD',excluded:false}],
    coverage:{selected:1,anchored:1,planned:1,estimated:0,unmodelled:0,unassigned:0,missing_rates:[]}};
  if (usePartial) {
    payload.partial={count:1,actual:payload.actual,forecast:payload.forecast};
    payload.actual=[null,null];
    payload.forecast=[{low:null,center:null,high:null,items:[{kind:'План',title:'Другой счёт'}],item_count:1}];
    payload.coverage.selected=2;
  }
  if (history) {
    payload.partial.actual=[null,null];
    payload.partial.anchor='100';
    payload.partial.carried=1;
    payload.forecast_scope='partial';
    payload.history_as_of=[{amount:'90',count:1,carried:1,oldest_carried:'2026-12-29'},
      {amount:'100',count:changedScope ? 2 : 1,carried:1,oldest_carried:'2026-12-29'}];
  }
  return payload;
};
const root=centeredBalance(state,read);
assert.strictEqual(centeredBalance(state,read),root);
await new Promise(resolve=>setImmediate(resolve));
const nodes=n=>n instanceof Element?[n,...n.children.flatMap(nodes)]:[];
const by=predicate=>nodes(root).find(predicate);
assert.deepEqual(calls,['/balance/centered?days=14&currency=ALL']);
assert.equal(by(n=>n.attrs.class==='fin-centered-today').attrs.x1,'500');
assert.ok(by(n=>n.attrs.class==='fin-centered-actual') && by(n=>n.attrs.class==='fin-centered-band'));
assert.ok(by(n=>n.attrs.class==='fin-centered-plan'));
const detail=by(n=>n.id==='fin-centered-detail');
const plot=by(n=>n.className==='fin-lines-plot');
const slider=by(n=>n.type==='range');
assert.match(detail.textContent,/сегодня.*Факт.*100/);
plot.onpointermove({type:'pointermove',pointerType:'mouse',clientX:400});
assert.match(detail.textContent,/Прогноз.*94.*92.*97/);
plot.onpointerdown({type:'pointerdown',pointerType:'touch',clientX:0});
assert.match(detail.textContent,/Факт.*90/);
slider.value=2;
slider.oninput();
assert.match(slider.attrs['aria-valuetext'],/Прогноз.*94/);
assert.equal(by(n=>n.attrs['aria-label']==='Позиции прогноза на день').children[0].children[0],'План · Тест');
assert.equal(by(n=>n.attrs['aria-label']==='Позиции прогноза на день').children[1].children[0],
  'Оценка · Нерегулярные расходы · Еда · −3 USD · диапазон 2 — 5 USD · уверенность средняя');
usePartial=true;
await root.reload();
assert.ok(by(n=>n.attrs.class==='fin-centered-actual fin-centered-partial'));
assert.ok(by(n=>n.attrs.class==='fin-centered-future fin-centered-partial'));
const partialDetail=by(n=>n.id==='fin-centered-detail');
assert.match(partialDetail.textContent,/Известная часть · 1 из 2 счетов.*Прогноз.*94/);
assert.equal(by(n=>n.attrs['aria-label']==='Позиции прогноза на день').children[0].children[0],'План · Тест');
assert.equal(calls.length,2);
history=true;
await root.reload();
assert.ok(by(n=>n.attrs.class==='fin-centered-history'));
assert.equal(by(n=>n.attrs.class==='fin-centered-actual fin-centered-partial'),undefined);
by(n=>n.className==='fin-lines-plot').onpointerdown({type:'pointerdown',pointerType:'mouse',clientX:0});
assert.match(by(n=>n.id==='fin-centered-detail').textContent,/1 из 2 счетов.*Оценка прошлого.*90.*перенесено остатков: 1/);
changedScope=true;
await root.reload();
assert.equal(by(n=>n.attrs.class==='fin-centered-history'),undefined);
assert.equal(nodes(root).filter(n=>n.attrs.class==='fin-centered-history-point').length,2);

let refreshed=0;
root.onSelection=async()=>{refreshed++;};
const form=by(n=>n.tag==='form');
form.querySelectorAll=()=>[];
globalThis.FormData=class {getAll(){return [];} get(k){return k==="days"?"14":"ALL";}};
await form.onsubmit({preventDefault(){}});
assert.equal(refreshed,1);
assert.equal(calls[4],'/balances/selection');
assert.equal(calls[5],'/balance/centered?days=14&currency=ALL');
const fixture=(id, amount)=>({account:id,account_id:id,values:[amount],estimated:[false],anchors:[]});
const entries=[fixture('idle','0'),fixture('movement','0'),fixture('unknown',null),fixture('debt','-5')];
const wallet=portfolio({balances:{days:['2026-12-31'],currencies:{USD:{accounts:entries,lines:{accounts:[]}}}}},
  ()=>{}, [{id:'movement',name:'movement',currency:'USD'}]);
const find=id=>nodes(wallet.list).find(n=>n.title?.endsWith(id+' · USD'));
assert.equal(find('idle').hidden,true);
assert.equal(find('movement').hidden,false);
assert.equal(find('unknown').hidden,false);
assert.equal(find('debt').hidden,false);
wallet.setRoster([{id:'idle',name:'idle',currency:'USD'}]);
assert.equal(find('idle').hidden,false);
assert.equal(find('movement').hidden,true);
"""
    subprocess.run([node, "--input-type=module", "-e", script, component], check=True,
                   capture_output=True, text=True, encoding="utf-8", timeout=10)


@pytest.mark.asyncio
async def test_centered_composes_recurring_income_planned_expense_and_uncertain_variable_once(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    for n, month in enumerate(("2026-10", "2026-11", "2026-12")):
        await journal(f"host-{n}", kind="expense", title="Тестовый хостинг", amount="20",
                      day=month+"-05", account="Счёт")
        await journal(f"salary-{n}", kind="income", title="Тестовый работодатель", category="Зарплата",
                      amount="100", day=month+"-06", account="Счёт")
    monday = TODAY - timedelta(days=TODAY.weekday())
    for n in range(1, 15):
        day = monday - timedelta(weeks=n, days=-2)
        await journal(f"variable-{n}", kind="expense", title=f"Магазин {chr(1040+n)}",
                      amount="40" if n % 2 else "60", category="Продукты", day=day.isoformat(), account="Счёт")
    await journal("opening", kind="opening", title="Тестовый остаток", amount="1000",
                  day=TODAY.isoformat(), account="Счёт")
    await journal("host-plan", kind="bill", title="Тестовый хостинг", amount="25",
                  day="2027-01-05", account="Счёт")
    await journal("salary-plan", kind="receivable", title="Зарплата Тестовый работодатель", amount="110",
                  day="2027-01-06", account="Счёт")
    before = await dump()
    async with client(console_app()) as owner:
        reply = await owner.get("/console/api/finance/balance/centered", params={"days": 14, "currency": "USD"})
        month = await owner.get("/console/api/finance/calendar/month", params={"month": "2027-01"})
    assert reply.status_code == month.status_code == 200
    result = reply.json()
    assert result["actual"][-1] == "1000"
    assert result["coverage"]["planned"] == 2 and result["coverage"]["estimated"] > 0
    expected = month.json()["expected"]
    assert sum(e["title"] == "Тестовый хостинг" for e in expected) == 1
    assert sum("Тестовый работодатель" in e["title"] for e in expected) == 1
    future = result["forecast"]
    assert sum(p["center"] is not None for p in future) == 14
    assert any(Decimal(p["low"]) < Decimal(p["high"]) for p in future)
    by_day = dict(zip(result["dates"][result["radius"] + 1:], future, strict=True))
    assert [i["title"] for i in by_day["2027-01-05"]["items"]].count("Тестовый хостинг") == 1
    assert sum("Тестовый работодатель" in i["title"] for i in by_day["2027-01-06"]["items"]) == 1
    assert await dump() == before


@pytest.mark.asyncio
async def test_confirmed_recurring_obligations_route_to_centered_balance_without_posting(sqlite_db, monkeypatch):
    from sqlalchemy import text
    from test_finance_calendar_month import OBLIGATIONS

    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    await journal("opening", kind="opening", title="Остаток", amount="100", day="2026-12-31", account="Счёт")
    key = balance_forecast._legacy_id("USD", "Счёт")
    for index, month in enumerate(("10", "11", "12")):
        await journal(f"past-{index}", kind="expense", title="Хостинг", amount="10",
                      day=f"2026-{month}-01", account="Счёт")
    async with sqlite_db() as session:
        for ddl in OBLIGATIONS:
            await session.execute(text(ddl))
        # Exact subscription, approximate income, unknown account, and wrong currency.
        for ident, title, direction, currency, schedule, amount, estimate in (
            (1, "Хостинг", "i_owe", "USD", {"account_id": key}, 10, False),
            (2, "Оплата проекта", "owed_to_me", "USD", {"account_id": key, "estimate": True}, 25, True),
            (3, "Неизвестный счёт", "i_owe", "USD", {}, 99, False),
            (4, "Другая валюта", "i_owe", "EUR", {"account_id": key}, 99, False),
        ):
            await session.execute(text(
                "INSERT INTO fin_obligations VALUES (:id,:title,'subscription',:direction,:currency,'active','manual:self',:schedule)"),
                {"id": ident, "title": title, "direction": direction, "currency": currency, "schedule": json.dumps(schedule)})
            await session.execute(text(
                "INSERT INTO fin_plan_items VALUES (:id,:id,:direction,'2027-01-01',NULL,NULL,:amount,:estimate,:currency,'planned',NULL)"),
                {"id": ident, "direction": direction, "amount": amount, "estimate": estimate, "currency": currency})
        await session.execute(text(
            "INSERT INTO fin_obligations VALUES (5,'Долг без срока','debt','owed_to_me','USD','active','manual:self','{}')"))
    before = await dump()
    async with client(console_app()) as owner:
        answer = await owner.get("/console/api/finance/balance/centered", params={"days": 7, "currency": "USD"})
    assert answer.status_code == 200, answer.text
    result = answer.json()
    assert result["coverage"]["planned"] == 1 and result["coverage"]["estimated"] == 1
    assert result["coverage"]["unassigned"] == 1
    assert result["income_evidence"]["unscheduled_receivables"] == 1
    assert Decimal(result["forecast"][0]["center"]) == Decimal(result["actual"][-1]) + 15
    assert {item["title"] for item in result["forecast"][0]["items"]} == {"Хостинг", "Оплата проекта"}
    assert await dump() == before


@pytest.mark.asyncio
async def test_obligation_account_validation_uses_exact_personal_currency(monkeypatch):
    from dashboard.console.finance import obligations_api
    from fastapi import HTTPException

    own, foreign = "a" * 64, "b" * 64

    async def report(**kwargs):
        return {"account_options": [{"id": own, "currency": "USD", "owner": "self"},
                                    {"id": foreign, "currency": "USD", "owner": "other"}]}

    monkeypatch.setattr(finance_overview, "read", report)
    await obligations_api._check_schedule_account({"account_id": own}, "USD")
    await obligations_api._check_schedule_account({}, "USD")
    for ident, code in ((own, "EUR"), (foreign, "USD"), ("c" * 64, "USD"), ("bad", "USD")):
        with pytest.raises(HTTPException) as denied:
            await obligations_api._check_schedule_account({"account_id": ident}, code)
        assert denied.value.status_code == 422


@pytest.mark.asyncio
async def test_typed_receivable_window_preserves_indeterminate_date_and_amount_range(sqlite_db, monkeypatch):
    from sqlalchemy import text
    from test_finance_calendar_month import OBLIGATIONS

    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    structured = {"period": "once", "due_earliest": "2027-01-01",
                  "due_latest": "2027-01-02", "account_id": "a"}
    vague = {"period": "once", "due_latest": "2027-01-02"}
    async with sqlite_db() as session:
        for ddl in OBLIGATIONS:
            await session.execute(text(ddl))
        for ident, schedule in ((1, structured), (2, vague)):
            await session.execute(text(
                "INSERT INTO fin_obligations VALUES (:id,'Тестовый долг','debt','owed_to_me','USD','active','manual:self',:schedule)"),
                {"id": ident, "schedule": json.dumps(schedule)})
            await session.execute(text(
                "INSERT INTO fin_plan_items VALUES (:id,:id,'owed_to_me',NULL,'Подтверждённое окно','2027-01-02',30,0,'USD','planned',NULL)"),
                {"id": ident})
    before = await dump()
    entries = await calendar_expected.owed(date(2027, 1, 1), date(2027, 2, 1))
    assert entries[0]["timing_window"] and entries[0]["due_start"] == "2027-01-01"
    assert entries[0]["day"] == "2027-01-02" and entries[0]["floating"]
    assert "timing_window" not in entries[1]
    result = chart(overview(account("a", "Счёт A")), entries)
    assert [(p["low"], p["high"]) for p in result["forecast"]] == [("20", "50"), ("50", "50")]
    assert result["forecast"][0]["items"][0]["due_start"] == "2027-01-01"
    assert result["coverage"]["planned"] == result["coverage"]["incoming"] == 1
    assert await dump() == before
