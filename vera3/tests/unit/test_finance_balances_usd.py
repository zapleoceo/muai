"""Общий вид остатков в USD и цвета счетов."""
from datetime import date

import pytest
from dashboard.console.finance import balances, balances_carry, balances_usd, ledger


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 2))


def rate(code, value, gap=False):
    return {"base": code, "quote": "USD", "rate": value, "source": "monobank", "quoted_at": "2026-01-02T00:00:00Z",
            "stale": False, "approximate": False, "gap": gap, "reason": "нет курса" if gap else None}


def row(currency, amount, account="Карта"):
    return {"kind": "opening", "day": "2026-01-01", "amount": amount, "currency": currency, "account": account}


def report(config=()):
    rows = [row("USD", "100"), row("UAH", "4000"), row("VND", "250000")]
    return balances.timeline(rows, list(config), "2026-01")


def test_combined_total_uses_today_rate_and_signs_source():
    rates = {"USD": rate("USD", "1"), "UAH": rate("UAH", "0.025"), "VND": rate("VND", "0.00004")}
    out = balances_usd.combine(report(), rates)
    assert out["currency"] == "USD"
    assert out["totals"] == ["210.00", "210.00"]
    assert out["rates"]["UAH"]["source"] == "monobank" and out["gaps"] == []


def test_missing_rate_breaks_line_without_substitution():
    rates = {"USD": rate("USD", "1"), "UAH": rate("UAH", None, gap=True), "VND": rate("VND", "0.00004")}
    out = balances_usd.combine(report(), rates)
    assert out["totals"] == [None, None]
    assert out["gaps"] == [{"currency": "UAH", "reason": "нет курса"}]


def test_unselected_currency_is_not_needed():
    cfg = [{"id": "UAH", "excluded": ["карта"]}]
    rates = {"USD": rate("USD", "1"), "UAH": rate("UAH", None, gap=True), "VND": rate("VND", "0.00004")}
    assert balances_usd.combine(report(cfg), rates)["totals"] == ["110.00", "110.00"]


def test_color_is_part_of_timeline():
    cfg = [{"id": "USD", "colors": {"карта": "#aabbcc"}}]
    assert report(cfg)["currencies"]["USD"]["accounts"][0]["color"] == "#aabbcc"
    assert report()["currencies"]["USD"]["accounts"][0]["color"] is None


def test_color_must_be_hex():
    with pytest.raises(ValueError):
        balances.Color(month="2026-01", currency="USD", rev=0, account="Карта", color="red")


def test_hidden_and_color_reach_lines():
    cfg = [{"id": "USD", "colors": {"карта": "#aabbcc"}, "hidden": ["карта"]}]
    account = balances.lines(report(cfg)["currencies"]["USD"])["accounts"][0]
    assert (account["color"], account["hidden"], account["in_total"]) == ("#aabbcc", True, True)


def test_shown_model():
    assert balances.Shown(month="2026-01", currency="USD", rev=0, account="Карта", shown=False).shown is False


def test_since_names_first_known_day_per_currency():
    rates = {"USD": rate("USD", "1"), "UAH": rate("UAH", "0.025"), "VND": rate("VND", "0.00004")}
    out = balances_usd.combine(report(), rates)
    assert out["since"] == {"USD": "2026-01-01", "UAH": "2026-01-01", "VND": "2026-01-01"}
    nothing = balances.timeline([row("USD", "100")], [{"id": "EUR", "snapshots": [
        {"day": "2026-01-01", "account": "Карта", "balance": None}]}], "2026-01")
    out = balances_usd.combine(nothing, {"USD": rate("USD", "1"), "EUR": rate("EUR", "1.1")})
    assert out["totals"] == [None, None] and out["since"]["EUR"] is None and out["gaps"] == []


def test_missing_lists_included_accounts_without_todays_balance():
    rows = [row("USD", "100"), row("EUR", "50", "Евро")]
    cfg = [{"id": "EUR", "snapshots": [{"day": "2026-01-02", "account": "Новый", "balance": None}]}]
    rates = {"USD": rate("USD", "1"), "EUR": rate("EUR", "1.1")}
    # Подтверждённый отчёт не продлевает остаток после последней точки (Jan 2 — сегодня).
    out = balances_usd.combine(balances.timeline(rows, cfg, "2026-01", confirmed=True), rates)
    found = {(m["currency"], m["account"].casefold()): m["last_known"] for m in out["missing"]}
    assert found == {("USD", "карта"): "2026-01-01", ("EUR", "евро"): "2026-01-01", ("EUR", "новый"): None}
    cfg[0]["excluded"] = ["новый", "евро"]
    out = balances_usd.combine(balances.timeline(rows, cfg, "2026-01", confirmed=True), rates)
    assert [m["account"] for m in out["missing"]] == ["Карта"]


def test_total_takes_last_known_balance_and_zero_when_there_never_was_one():
    rows = [row("USD", "100"), row("EUR", "50", "Наличные")]
    cfg = [{"id": "EUR", "snapshots": [{"day": "2026-01-02", "account": "Новый", "balance": None},
                                       {"day": "2026-01-02", "account": "Mono", "balance": "0"}]}]
    data = balances.timeline(rows, cfg, "2026-01", confirmed=True)
    euro = data["currencies"]["EUR"]
    assert euro["totals"] == [None, "50"]  # до первого остатка Mono итог неизвестен, прошлое не достраивается
    assert next(a for a in euro["accounts"] if a["account"] == "Наличные")["values"] == ["50", None]
    out = balances_usd.combine(data, {"USD": rate("USD", "1"), "EUR": rate("EUR", "2")})
    assert out["totals"] == [None, "200.00"]
    assert out["carried"] == [True, True]  # «Новый» без остатка никогда — допущение на каждый день


def test_carried_is_marked_per_day_and_a_real_zero_is_not():
    cfg = [{"id": "USD", "snapshots": [{"day": "2026-01-01", "account": "Нал", "balance": "5"},
                                       {"day": "2026-01-01", "account": "Mono", "balance": "0"},
                                       {"day": "2026-01-02", "account": "Mono", "balance": "0"}]},
           {"id": "EUR", "snapshots": [{"day": f"2026-01-0{n}", "account": "Mono EUR", "balance": "0"} for n in (1, 2)]}]
    data = balances.timeline([], cfg, "2026-01", confirmed=True)
    usd, eur = data["currencies"]["USD"], data["currencies"]["EUR"]
    assert usd["carried"] == [False, True] and eur["carried"] == [False, False]
    assert [(r["start"], r["estimated"]) for r in balances.lines(usd)["total"]] == [(0, False), (1, True)]
    out = balances_usd.combine(data, {"USD": rate("USD", "1"), "EUR": rate("EUR", None, gap=True)})
    assert out["totals"] == ["5.00", "5.00"] and out["gaps"] == []  # нулю курс не нужен
    assert out["carried"] == [False, True] and [m["account"] for m in out["missing"]] == ["Нал"]


def test_nonzero_carried_balance_still_needs_a_rate():
    data = balances.timeline([row("USD", "100"), row("EUR", "50")], [], "2026-01", confirmed=True)
    out = balances_usd.combine(data, {"USD": rate("USD", "1"), "EUR": rate("EUR", None, gap=True)})
    assert out["totals"] == [None, None] and [g["currency"] for g in out["gaps"]] == ["EUR"]


def test_estimate_today_does_not_replace_the_last_confirmed_balance():
    account = {"values": ["5", None, "7", "8"], "estimated": [False, False, False, True]}
    assert balances_carry.forward(account) == {"values": ["5", None, "7", "7"], "estimated": [False] * 4,
                                               "carried": [False, False, False, True]}


def estimated_report(snapshots):
    rows = [row("USD", "100")]
    cfg = [{"id": "USD", "snapshots": snapshots}]
    return balances.timeline(rows, cfg, "2026-01", confirmed=True)


def test_estimated_today_is_replaced_by_the_last_confirmed_balance():
    snaps = [{"day": "2026-01-01", "account": "Мono", "balance": "7"},
             {"day": "2026-01-02", "account": "Мono", "balance": "8", "estimated": True}]
    report = estimated_report(snaps)
    out = balances_usd.combine(report, {"USD": rate("USD", "1")})
    mono = next(m for m in out["missing"] if m["account"] == "Мono")
    assert mono["last_known"] == "2026-01-01"  # оценка 2 января не считается подтверждённой
    assert out["totals"][-1] == "107.00"  # в итог вошёл подтверждённый остаток 7, а не оценка 8


def test_last_known_skips_estimated_points():
    snaps = [{"day": "2026-01-01", "account": "Мono", "balance": "7", "estimated": True},
             {"day": "2026-01-02", "account": "Мono", "balance": "8", "estimated": True}]
    out = balances_usd.combine(estimated_report(snaps), {"USD": rate("USD", "1")})
    assert next(m for m in out["missing"] if m["account"] == "Мono")["last_known"] is None


def card_entry(day, amount, **overrides):
    return {"id": "bybit-fixture", "source": "Bybit Card", "kind": "expense", "day": day, "amount": amount,
            "currency": "USD", "account": "Bybit Card", **overrides}


def test_card_channel_is_the_bybit_account_not_a_phantom_one():
    rows = [card_entry("2026-01-02", "10")]
    cfg = [{"id": "USD", "snapshots": [{"day": "2026-01-01", "account": "Bybit", "balance": "100"}]}]
    out = balances_usd.combine(balances.timeline(rows, cfg, "2026-01", confirmed=True), {"USD": rate("USD", "1")})
    accounts = balances.timeline(rows, cfg, "2026-01")["currencies"]["USD"]["accounts"]
    assert [a["account"] for a in accounts] == ["Bybit"]
    assert out["missing"] == []  # «Bybit Card» не создаёт отдельный счёт без остатка


def test_card_movements_after_snapshot_move_balance_without_double_count():
    rows = [card_entry("2026-01-01", "10"), card_entry("2026-01-02", "15")]
    cfg = [{"id": "USD", "snapshots": [{"day": "2026-01-01", "account": "Bybit", "balance": "100"}]}]
    usd = balances.timeline(rows, cfg, "2026-01")["currencies"]["USD"]
    # 1 января снимок уже учитывает расход того же дня (остаётся 100), 2 января расход уменьшает остаток.
    assert usd["totals"] == ["100", "85"]


def test_card_alias_does_not_move_same_named_manual_account_or_convert_currencies():
    rows = [card_entry("2026-01-02", "15"),
            card_entry("2026-01-02", "10", id="manual", source="Вручную"),
            card_entry("2026-01-02", "20", currency="VND")]
    cfg = [{"id": "USD", "snapshots": [{"day": "2026-01-01", "account": "Bybit", "balance": "100"},
                                        {"day": "2026-01-01", "account": "Bybit Card", "balance": "50"}]},
           {"id": "VND", "snapshots": [{"day": "2026-01-01", "account": "Bybit Card", "balance": "70"}]}]
    groups = balances.timeline(rows, cfg, "2026-01")["currencies"]
    usd = {account["account"]: account["values"][-1] for account in groups["USD"]["accounts"]}
    assert usd == {"Bybit": "85", "Bybit Card": "40"}
    assert groups["VND"]["totals"] == ["70", "50"]
