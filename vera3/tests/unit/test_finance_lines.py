"""Balance lines per account: synthetic accounts only, no conversion, gaps stay gaps."""
from datetime import date

import pytest
from dashboard.console.finance import balances, ledger

MONTH = "2026-01"


def snap(day, account, value, **kw):
    return {"day": day, "account": account, "balance": value, **kw}


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 6))


def test_gap_breaks_the_line_and_the_total():
    cfg = [{"id": "USD", "snapshots": [snap("2026-01-01", "Карта A", "100"), snap("2026-01-02", "Карта A", "140"),
                                       snap("2026-01-05", "Карта A", "90"), snap("2026-01-06", "Карта A", "95"),
                                       snap("2026-01-01", "Карта B", "10"), snap("2026-01-06", "Карта B", "20")]}]
    group = balances.timeline([], cfg, MONTH, confirmed=True)["currencies"]["USD"]
    # Without movements in between, a closing balance carries to the next anchor.
    lines = balances.lines(group)
    a, b = lines["accounts"]
    assert a["account"] == "Карта A"
    assert a["runs"] == [{"start": 0, "values": ["100", "140", "140", "140", "90", "95"], "estimated": False}]
    assert lines["total"][0]["values"][-1] == "115"

    gap = balances.lines({"accounts": [{"account": "Карта A", "excluded": False,
                                        "values": ["1", "2", None, None, "3", "4"], "estimated": [False] * 6}],
                          "totals": ["1", "2", None, None, "3", "4"]})
    assert [(r["start"], r["values"]) for r in gap["accounts"][0]["runs"]] == [(0, ["1", "2"]), (4, ["3", "4"])]
    assert [r["start"] for r in gap["total"]] == [0, 4]


def test_estimate_splits_run_but_is_not_a_total():
    group = {"accounts": [{"account": "Mono", "excluded": False, "values": ["5", "6", "7"],
                           "estimated": [False, True, False]}], "totals": ["5", None, "7"]}
    lines = balances.lines(group)
    assert [(r["start"], r["estimated"]) for r in lines["accounts"][0]["runs"]] == [(0, False), (1, True), (2, False)]
    assert [r["start"] for r in lines["total"]] == [0, 2]


def test_bidv_retains_only_confirmed_closing_balances_on_known_dates():
    config = [{"id": "VND", "snapshots": [snap("2026-01-01", "BIDV", "1000"),
                                          snap("2026-01-03", "BIDV", "900", estimated=True),
                                          snap("2026-01-05", "BIDV", "800")]}]
    row = {"kind": "expense", "day": "2026-01-02", "amount": "10", "currency": "VND", "account": "BIDV"}
    result = balances.timeline([row], config, MONTH, confirmed=True)["currencies"]["VND"]
    assert result["accounts"][0]["values"] == ["1000", None, None, None, "800", None]
    assert result["totals"] == ["1000", None, None, None, "800", "800"]


def test_two_currencies_are_never_summed():
    cfg = [{"id": "USD", "snapshots": [snap("2026-01-01", "Карта A", "100")]},
           {"id": "VND", "snapshots": [snap("2026-01-01", "Карта V", "50000")]}]
    data = balances.timeline([], cfg, MONTH, confirmed=True)["currencies"]
    usd, vnd = balances.lines(data["USD"]), balances.lines(data["VND"])
    assert usd["total"][0]["values"][0] == "100"
    assert vnd["total"][0]["values"][0] == "50000"
    assert [a["account"] for a in usd["accounts"]] == ["Карта A"]


def test_excluded_and_foreign_accounts_stay_out_of_personal_total():
    rows = [{"kind": "opening", "day": "2026-01-01", "amount": "30", "currency": "USD", "account": "Чужая",
             "account_owner": "other"}]
    cfg = [{"id": "USD", "excluded": ["вклад"], "snapshots": [snap("2026-01-01", "Карта A", "100"),
                                                              snap("2026-01-01", "Вклад", "900")]}]
    group = balances.timeline(rows, cfg, MONTH, confirmed=True)["currencies"]["USD"]
    lines = balances.lines(group)
    assert {a["account"]: a["in_total"] for a in lines["accounts"]} == {"Вклад": False, "Карта A": True}
    assert lines["total"][0]["values"][0] == "100"


@pytest.mark.asyncio
async def test_overview_lines_exclude_mother_mono_accounts(sqlite_db):
    from dashboard.console.finance import mono_sync, overview
    from dashboard.console.studio_team import state as st

    day = ledger.today().isoformat()
    await st.put(mono_sync.STORE, "self", {"accounts": {"mock-s": {"account": "Fixture self", "currency": "USD"}}})
    await st.put(mono_sync.STORE, "mother", {"accounts": {"mock-m": {"account": "Fixture mother", "currency": "USD"}}})
    await st.put(balances.STORE, "USD", {"snapshots": [snap(day, "Fixture self", "10", mono="mock-s"),
                                                       snap(day, "Fixture mother", "500", mono="mock-m")]})
    lines = (await overview.read())["balances"]["currencies"]["USD"]["lines"]
    assert [a["account"] for a in lines["accounts"]] == ["Fixture self"]
    assert lines["total"][-1]["values"][-1] == "10"
