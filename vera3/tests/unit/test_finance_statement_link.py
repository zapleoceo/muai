from datetime import timedelta

import pytest
from dashboard.console.finance.overview import matches_statement, statement_key


def test_statement_identity_and_reconciliation_not_based_on_amount_alone():
    key = statement_key("mock-account", "txn-x")
    assert key == statement_key("mock-account", "txn-x")
    assert key != statement_key("mock-account-2", "txn-x")
    assert "mock-account" not in key and "txn-x" not in key
    account = {"account": "Fixture", "currency": "USD"}
    tx = {"day": "2026-01-01", "amount": "-10.00"}
    booked = {**account, "movement_day": tx["day"], "amount": "10", "kind": "expense"}
    assert not matches_statement(booked, key, account, tx)
    assert matches_statement({**booked, "proof": "mono:v1:" + key}, key, account, tx)
    assert not matches_statement({**booked, "proof": "mono:v1:" + key, "currency": "VND"}, key, account, tx)
    received = {**booked, "proof": "mono:v1:" + key, "kind": "receivable"}
    assert matches_statement(received, key, account, {**tx, "amount": "10.00"}) and not matches_statement(received, key, account, tx)


@pytest.mark.asyncio
async def test_overview_deduplicates_only_proven_statement_link(sqlite_db):
    from dashboard.console.finance import ledger, mono_sync, overview
    from dashboard.console.studio_team import state as st

    day = ledger.today().isoformat()
    account = {"account": "Fixture self", "currency": "USD", "cursor": 0}
    other = {"account": "Fixture self", "currency": "USD", "cursor": 0}
    await st.put(mono_sync.STORE, "self", {"accounts": {"mock-s": account}, "since": 1})
    await st.put(mono_sync.STORE, "mother", {"accounts": {"mock-m": other}, "since": 1})
    tx = {"day": day, "amount": "-10"}
    await st.put(mono_sync.CACHE, "mock-s:" + day[:7], {"items": {"txn-x": tx, "txn-y": tx}})
    await st.put(mono_sync.CACHE, "mock-m:" + day[:7], {"items": {"txn-z": tx}})
    initial = await overview.read()
    key = statement_key("mock-s", "txn-x")
    record = ledger.Record(rev=0, kind="expense", amount="10", category="Fixture", title="Confirmed expense",
                           currency="USD", account=account["account"], day=day)
    await st.edit(ledger.STORE, "fixture-booked", 0, {**record.clean(), "proof": "mono:v1:" + key})
    updated = await overview.read()
    assert len(initial["items"]) == len(updated["items"]) == 3
    by_id = {r["id"]: r for r in updated["items"]}
    assert by_id["fixture-booked"]["statement_verified"]
    assert "statement:" + key not in by_id
    own_statement = by_id["statement:" + statement_key("mock-s", "txn-y")]
    other_statement = by_id["statement:" + statement_key("mock-m", "txn-z")]
    assert other_statement["outside_owner"]
    assert own_statement["account_id"] == by_id["fixture-booked"]["account_id"]
    assert own_statement["account_id"] != other_statement["account_id"]
    assert len({a["name"] for a in updated["account_options"]}) == 1
    assert initial["account_options"] == updated["account_options"]


@pytest.mark.asyncio
async def test_overview_counts_posted_bybit_card_purchase_once_when_in_sync_cache(sqlite_db, monkeypatch):
    from dashboard.console.finance import balances, bybit, bybit_sync, ledger, overview
    from dashboard.console.studio_team import state as st

    today = ledger.today()
    day = today.isoformat()
    ident = "bybit-" + "a" * 32
    proof = "b" * 64
    scope = "fixture"
    monkeypatch.setattr(bybit, "account_scope", lambda: scope)
    await st.put(balances.STORE, "USD", {"snapshots": [
        {"day": (today - timedelta(days=1)).isoformat(), "account": "Bybit", "balance": "100", "provider": "bybit"}]})
    candidate = {"id": ident, "day": day, "amount": "12", "currency": "USD", "kind": "expense",
                 "title": "Card purchase", "source": bybit_sync.CHANNEL, "proof": proof}
    await st.put(bybit_sync.STORE, scope + "/" + day[:7], {"items": {ident: candidate}})
    record = ledger.Record(rev=0, kind="expense", day=day, amount="12", currency="USD", title="Card purchase",
                           account=bybit_sync.CHANNEL)
    await st.edit(ledger.STORE, ident, 0, {**record.clean(), "source": bybit_sync.CHANNEL, "proof": proof})

    report = await overview.read()
    [operation] = report["items"]
    assert operation["id"] == ident and operation["origin"] == "ledger"
    [account] = report["balances"]["currencies"]["USD"]["accounts"]
    assert account["account"] == "Bybit" and account["values"][-1] == "88"


@pytest.mark.asyncio
async def test_history_cursor_keeps_older_months_and_has_no_overlap(sqlite_db):
    from dashboard.console.finance import ledger, mono_sync, overview
    from dashboard.console.studio_team import state as st

    recent = ledger.today()
    earlier = recent.replace(day=1) - timedelta(days=1)
    account = {"account": "Fixture", "currency": "USD", "cursor": 0}
    await st.put(mono_sync.STORE, "self", {"accounts": {"mock-s": account}, "since": 1})
    for day, n in ((recent.isoformat(), 501), (earlier.isoformat(), 1)):
        await st.put(mono_sync.CACHE, "mock-s:" + day[:7], {"items": {
            f"mock-{day}-{i}": {"day": day, "amount": "1"} for i in range(n)
        }})
    first = await overview.read()
    second = await overview.read(**first["next"])
    assert len(first["items"]) == 500
    assert len(second["items"]) == 2
    assert len({r["id"] for r in first["items"] + second["items"]}) == 502
    assert second["items"][-1]["day"] == earlier.isoformat()
    assert second["next"] is None
