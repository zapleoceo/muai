"""Bybit integration with synthetic results, no exchange connection."""
import asyncio
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    bybit,
    bybit_guard,
    bybit_ledger,
    bybit_pay,
    bybit_sync,
    ledger,
)
from dashboard.console.studio_team import state as st
from financier_support import ddl, sql
from vera_shared.finance import repo

BASE = "/console/api/finance"
SYNC = BASE + "/bybit/sync"
STATUS = BASE + "/bybit/status"
MONTH = {"month": "2026-01"}
URL = BASE + "/suggestions?month=2026-01"
BALANCES = BASE + "/balances?month=2026-01"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def exchange(monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 7))
    monkeypatch.setattr(bybit, "account_scope", lambda: "a"*64)
    monkeypatch.setattr(bybit, "configured", lambda: True)
    monkeypatch.delenv("VERA_FINANCE_SOURCES", raising=False)
    at = int(datetime(2026, 1, 1, tzinfo=st.TZ).timestamp()*1000)
    card = {"id": "c"*64, "kind": "expense", "amount": "12.50", "currency": "USD", "at": at}
    result = {"configured": True, "scope": "all", "total_usd": "100.40",
              "transactions": [card, card, {**card, "kind": "refund", "id": "d"*64, "amount": "9"},
                               {**card, "kind": "pending"}, {**card, "at": at-1}],
              "hold": 3, "pending": 1, "declined": 1, "ignored": 0, "errors": []}
    calls = []

    async def snapshot(left, right, progress=None, until=None):
        calls.append((left, right))
        assert left == at
        return result

    monkeypatch.setattr(bybit, "snapshot", snapshot)
    return result, calls


async def test_authenticated_sync_without_automatic_posting(sqlite_db, exchange, monkeypatch):
    app = console_app()
    result, calls = exchange
    async with client(app, signed_in=False) as c:
        assert (await c.get(STATUS)).status_code == 401
        assert (await c.post(SYNC, json=MONTH)).status_code == 401
    async with client(app) as c:
        assert (await c.post(SYNC, json=MONTH, headers={"origin": "https://bad.invalid"})).status_code == 403
        assert (await c.post(SYNC, json={"month": "2026-04"})).status_code == 422
        assert (await c.get(STATUS)).json()["last_sync"] is None
        assert not calls
        first = (await c.post(SYNC, json=MONTH)).json()
        assert first["snapshot_saved"] and first["scope"] == "all"
        assert first["counts"] == {"received": 5, "added": 2, "hold": 3, "pending": 1, "declined": 1, "ignored": 2}
        assert first == (await c.get(STATUS)).json()
        assert (await c.post(SYNC, json=MONTH)).json()["counts"]["added"] == 0
        report = (await c.get(BALANCES)).json()["currencies"]["USD"]
        assert report["totals"] == [None]*6 + ["100.40"]
        assert report["rev"] == 1
        assert not (await c.get(BASE + "?month=2026-01")).json()["items"]
        page = (await c.get(URL)).json()
        assert page["channels"] == ["Bybit Card"]
        assert len(page["items"]) == 2
        assert {item["kind"] for item in page["items"]} == {"expense", "refund"}
        history = BASE + "/history?month=2026-01"
        review = (await c.get(history)).json()
        assert review["enabled"] and len(review["items"]) == 2
        assert all(not r["posted"] and r["reason"] for r in review["items"])
        assert {r["id"] for r in review["items"]} == {r["id"] for r in page["items"]}
        key = page["items"][0]["id"]
        assert (await c.get(BASE + "/evidence/" + key)).status_code == 200
        payload = {"kind": "expense", "amount": "12.50", "title": "Тест", "day": "2026-01-01",
                   "account": "Bybit", "currency": "USD", "rev": 0, "payer": "self", "account_owner": "self"}
        assert (await c.post(BASE + "/" + key, json=payload)).status_code == 200
        assert len((await c.get(URL)).json()["items"]) == 1
        rows = (await c.get(history)).json()["items"]
        assert len(rows) == 2 and [r["id"] for r in rows if r["posted"]] == [key]
        assert (await c.post(BASE + "/" + key + "/undo", json={"rev": 1})).status_code == 200
        assert len((await c.get(URL)).json()["items"]) == 2
        assert not any(r["posted"] for r in (await c.get(history)).json()["items"])
        assert len(calls) == 2
        monkeypatch.setattr(bybit, "account_scope", lambda: "b"*64)
        assert not (await c.get(URL)).json()["items"]
        assert not (await c.get(history)).json()["items"]
        assert (await c.get(BASE + "/evidence/" + key)).status_code == 404
        assert (await c.get(STATUS)).json()["last_sync"] is None
        monkeypatch.setattr(bybit, "account_scope", lambda: "")
        monkeypatch.setattr(bybit, "configured", lambda: False)
        assert (await c.post(SYNC, json=MONTH)).json()["errors"] == ["config"]
        assert (await c.get(BASE + "/evidence/" + key)).status_code == 404
        assert len(calls) == 2


async def _ledger(db):
    await ddl(db, ("CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, external_hash TEXT, counterparty_raw TEXT,"
                   " status TEXT, explained_by TEXT, explanation TEXT, updated_at TIMESTAMP)",
                   "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, edited_by_owner BOOLEAN)"))
    for n, letter in enumerate("cde", start=1):
        await sql(db, "INSERT INTO fin_transactions (id, external_hash) VALUES (:n, :h)",
                  {"n": n, "h": bybit_sync.HASH + letter*64})


async def _items():
    return (await st.find(bybit_sync.STORE, "a"*64 + "/2026-01"))["items"]


async def test_reread_adds_the_shop_to_the_same_operation(sqlite_db, exchange):
    result, _ = exchange
    await _ledger(sqlite_db)
    first = result["transactions"][0]
    result["transactions"] = [first, {**first, "id": "d"*64}, {**first, "id": "e"*64}]
    await bybit_sync.sync("2026-01")
    before = await _items()
    assert {i["title"] for i in before.values()} == {"Покупка по карте · Bybit"}
    await sql(sqlite_db, "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation='Еда' WHERE id=2")
    await sql(sqlite_db, "INSERT INTO fin_explanations VALUES (3, 1)")
    # Другая сумма в повторном ответе сохранённую операцию не меняет
    result["transactions"] = [{**tx, "merchant": "Shop One", "amount": "99"} for tx in result["transactions"]]
    assert (await bybit_sync.sync("2026-01"))["counts"]["added"] == 0
    after = await _items()
    named, *decided = sorted(after, key=lambda key: after[key]["proof"])
    assert after.keys() == before.keys() and all(after[key] == before[key] for key in decided)
    assert after[named] == {**before[named], "title": "Покупка по карте · Shop One",
                            "merchant": {**before[named]["merchant"], "name": "Shop One"}}
    ledger_rows = "SELECT id, counterparty_raw, status, explanation, updated_at IS NOT NULL FROM fin_transactions ORDER BY id"
    kept = [(1, "Shop One", None, None, 1), (2, None, "explained", "Еда", 0), (3, None, None, None, 0)]
    assert await sql(sqlite_db, ledger_rows) == kept
    for name in ("", "Shop Two"):  # биржа не назвала магазин или назвала иначе: записанное остаётся
        result["transactions"] = [{**tx, "merchant": name} for tx in result["transactions"]]
        await bybit_sync.sync("2026-01")
        assert await _items() == after and await sql(sqlite_db, ledger_rows) == kept


@pytest.mark.parametrize("answer", ["UPDATE fin_transactions SET status='explained', explained_by='owner' WHERE id=1",
                                    "INSERT INTO fin_explanations VALUES (1, 1)"])
async def test_the_update_itself_refuses_an_answered_operation(sqlite_db, answer):
    await _ledger(sqlite_db)
    await sql(sqlite_db, answer)
    async with st.atomic(), st._use() as s:
        names = {bybit_sync.HASH + letter*64: "Shop One" for letter in "cd"}
        assert await repo.fill_counterparty(s, names) == 1
    assert await sql(sqlite_db, "SELECT id FROM fin_transactions WHERE counterparty_raw IS NOT NULL") == [(2,)]


async def test_a_number_instead_of_a_shop_is_shown_but_is_no_recipient(sqlite_db, exchange):
    result, _ = exchange
    await _ledger(sqlite_db)
    result["transactions"] = [{**result["transactions"][0], "merchant": "Card *1234"}]
    await bybit_sync.sync("2026-01")
    item, = (await _items()).values()
    assert item["title"] == "Покупка по карте · Card *1234"
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_transactions WHERE counterparty_raw IS NOT NULL") == [(0,)]


async def test_partial_scope_and_manual_balance_not_overwritten(sqlite_db, exchange):
    result, _ = exchange
    async with client(console_app()) as c:
        result.update(scope="unified", errors=["portfolio"])
        assert not (await c.post(SYNC, json=MONTH)).json()["snapshot_saved"]
        assert not (await c.get(BALANCES)).json()["currencies"]
        result.update(scope="all", errors=[])
        await c.post(SYNC, json=MONTH)
        result["total_usd"] = "0"
        assert (await c.post(SYNC, json=MONTH)).json()["snapshot_saved"]
        saved = (await c.get(BALANCES)).json()["currencies"]["USD"]
        assert saved["rev"] == 2 and saved["totals"][-1] == "0"
        payload = {**MONTH, "day": "2026-01-07", "account": "BYBIT", "currency": "USD", "rev": 2, "balance": "70"}
        assert (await c.post(BASE + "/balances/snapshot", json=payload)).status_code == 200
        assert (await c.post(SYNC, json=MONTH)).json()["errors"] == ["manual_snapshot"]
        assert (await c.get(BALANCES)).json()["currencies"]["USD"]["totals"][-1] == "70"


async def test_card_waits_for_the_key_and_reports_a_busy_one(sqlite_db, exchange, monkeypatch):
    waits = []

    def busy(scope, *, wait_s=0):
        waits.append((scope, wait_s))
        raise bybit_guard.Busy

    monkeypatch.setattr(bybit_guard, "hold", busy)
    async with client(console_app()) as c:
        assert (await c.post(SYNC, json=MONTH)).status_code == 409
        assert (await c.get(STATUS)).json()["last_sync"] is None
    assert waits == [("a" * 64, bybit_sync.CARD_WAIT)] and not exchange[1]
    assert bybit_sync.CARD_WAIT > bybit_ledger.REQUEST_BUDGET


async def test_slow_exchange_ends_the_card_read_within_its_budget(sqlite_db, exchange, monkeypatch):
    async def slow(*_):
        await asyncio.sleep(10)

    monkeypatch.setattr(bybit, "snapshot", slow)
    monkeypatch.setattr(bybit_sync, "CARD_BUDGET", 0.05)
    async with client(console_app()) as c:
        assert (await c.post(SYNC, json=MONTH)).status_code == 504
        assert (await c.get(STATUS)).json()["last_sync"] is None


async def test_an_unfinished_month_is_shown_as_partial_and_goes_on(sqlite_db, exchange, monkeypatch):
    result, _ = exchange
    card, refund = result["transactions"][0], result["transactions"][2]
    seen = []

    async def snapshot(left, right, progress, until):
        seen.append((right, sorted(progress)))
        progress["purchases"] = {"page": 2, "total": 45, "rows": [{"kind": "hold"}]}
        return {**result, "transactions": [refund], "errors": ["partial"]}

    async def rest(left, right, progress, until):
        seen.append((right, sorted(progress)))
        return {**result, "transactions": [refund, card]}

    async def month(c):
        page = (await c.get(URL)).json()
        return len(page["items"]), page["coverage"][0]["partial"], page["coverage"][0]["latest"]

    async with client(console_app()) as c:
        monkeypatch.setattr(bybit, "snapshot", snapshot)
        assert (await c.post(SYNC, json=MONTH)).json()["errors"] == ["partial"]
        assert await month(c) == (1, True, None)
        monkeypatch.setattr(bybit, "snapshot", rest)
        done = (await c.post(SYNC, json=MONTH)).json()
        assert done["errors"] == [] and done["counts"]["added"] == 1
        amount, partial, latest = await month(c)
        assert (amount, partial) == (2, False) and latest
        assert seen == [(seen[0][0], []), (seen[0][0], ["purchases"])]  # the same period, the kept pages
        # A later unfinished read keeps the time of the last whole one, and a repeat adds nothing: the data is whole.
        monkeypatch.setattr(bybit, "snapshot", snapshot)
        assert (await c.post(SYNC, json=MONTH)).json()["counts"]["added"] == 0
        assert await month(c) == (2, False, latest)


async def test_the_screen_and_the_statement_check_agree_on_a_month():
    end = datetime(2026, 2, 1, tzinfo=st.TZ)
    whole = {"items": {}, "at": end.isoformat()}
    assert bybit_sync.covers(whole, end) and bybit_sync.covers({**whole, "progress": {}}, end)
    assert not bybit_sync.covers({**whole, "at": (end - timedelta(seconds=1)).isoformat()}, end)
    assert not bybit_sync.covers({**whole, "at": None}, end) and not bybit_sync.covers(None, end)


def test_an_old_unfinished_read_starts_again():
    at = datetime.now().astimezone()
    fresh, old = ({"at": (at - age).isoformat(), "end": 5, "lists": {}} for age in (timedelta(), timedelta(hours=2)))
    assert bybit_sync._progress({"progress": fresh}, 9) is fresh
    assert bybit_sync._progress({"progress": old}, 9)["end"] == bybit_sync._progress(None, 9)["end"] == 9


def test_card_wait_and_read_fit_the_proxy_limit():
    conf = Path(__file__).resolve().parents[2] / "infra/nginx/my.zapleo.com.conf"
    limit = min(int(s) for s in re.findall(r"proxy_read_timeout (\d+)s", conf.read_text(encoding="utf8")))
    assert limit > bybit_sync.CARD_WAIT + bybit_sync.CARD_BUDGET


async def test_history_state_is_unknown_when_it_cannot_be_read(sqlite_db, exchange, monkeypatch):
    async with client(console_app()) as c:
        assert (await c.get(BASE + "/bybit/history")).json() == {"endpoints": None}  # таблиц в SQLite нет
        monkeypatch.setattr(bybit, "account_scope", lambda: "")
        assert (await c.get(BASE + "/bybit/history")).json() == {"endpoints": []}


@pytest.fixture(autouse=True)
def _no_feed(monkeypatch):
    """Таблицы здесь урезаны под обмен с Bybit: ленту операций обзор к ним не подключает."""
    monkeypatch.setenv("FINANCE_FEED", "off")


ACCOUNTS = "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, name TEXT, provider_ref TEXT)"
FEED = ("CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, external_hash TEXT, counterparty_raw TEXT,"
        " status TEXT, explained_by TEXT, explanation TEXT, explained_at TIMESTAMP, updated_at TIMESTAMP)")
EDITS = ("CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, edited_by_owner BOOLEAN, explanation TEXT,"
         " explained_at TIMESTAMP)")


async def _card_rows(c):
    overview = {r["id"]: r for r in (await c.get(BASE + "/overview")).json()["items"] if r["origin"] == "candidate"}
    waiting = {r["id"]: r for r in (await c.get(URL)).json()["items"]}
    month = {r["id"]: r for r in (await c.get(BASE + "/history?month=2026-01")).json()["items"]}
    assert overview.keys() == waiting.keys() == month.keys()
    return [(overview[k].get("explanation"), overview[k].get("needs_review", True), waiting[k].get("needs_review", True),
             month[k]["confirmation_required"]) for k in sorted(month, key=lambda k: month[k]["kind"])]


@pytest.mark.parametrize("answer", [
    "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation='Еда' WHERE id=1",
    "INSERT INTO fin_explanations VALUES (1, 1, 'Еда', NULL)"])
async def test_operation_explained_in_the_feed_is_not_asked_again(sqlite_db, exchange, answer):
    await ddl(sqlite_db, (ACCOUNTS, FEED, EDITS))
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1, 'Bybit', :r), (2, 'Чужой', :o)",
              {"r": "bybit:" + "a"*64, "o": "bybit:" + "b"*64})
    for n, letter in enumerate("cd", start=1):  # покупка и возврат: у обоих нет получателя
        await sql(sqlite_db, "INSERT INTO fin_transactions (id, account_id, external_hash) VALUES (:n, 1, :h)",
                  {"n": n, "h": bybit_sync.HASH + letter*64})
    async with client(console_app()) as c:
        await bybit_sync.sync("2026-01")
        asked = (None, True, True, True)
        assert await _card_rows(c) == [asked, asked]
        await sql(sqlite_db, answer)
        assert await _card_rows(c) == [("Еда", False, False, False), asked]
        assert not await st.rows(ledger.STORE)  # ответ в ленте проводкой не становится
        await sql(sqlite_db, "UPDATE fin_transactions SET account_id = 2")  # тот же номер на счёте другого пользователя
        assert await _card_rows(c) == [asked, asked]


async def test_explanation_by_a_rule_is_not_the_owners_word(sqlite_db, exchange):
    await ddl(sqlite_db, (ACCOUNTS, FEED))
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1, 'Bybit', :r)", {"r": "bybit:" + "a"*64})
    await sql(sqlite_db, "INSERT INTO fin_transactions (id, account_id, external_hash, status, explained_by, explanation)"
              " VALUES (1, 1, :h, 'explained', 'rule', 'Еда')", {"h": bybit_sync.HASH + "c"*64})
    async with client(console_app()) as c:
        await bybit_sync.sync("2026-01")
        assert all(row == (None, True, True, True) for row in await _card_rows(c))


async def test_funding_pay_candidate_uses_existing_owner_review_without_card_posting(sqlite_db, exchange, monkeypatch):
    await ddl(sqlite_db, (
        "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, provider_ref TEXT)",
        "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, external_hash TEXT,"
        " op_type TEXT, at TIMESTAMP, day DATE, amount NUMERIC, currency TEXT)",
    ))
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1, :ref), (2, :other)",
              {"ref": "bybit:" + "a"*64, "other": "bybit:" + "b"*64})
    await sql(sqlite_db, "INSERT INTO fin_transactions VALUES"
              " (1,1,:proof,'transaction_log','2026-01-01 09:03:00','2026-01-01',-7.125,'USDT'),"
              " (2,2,:other,'transaction_log','2026-01-01 09:03:00','2026-01-01',-7.125,'USDT'),"
              " (3,1,:unrelated,'transaction_log','2026-01-01 09:03:00','2026-01-01',7.125,'USDT')",
              {"proof": bybit_pay.PREFIX + "c"*64, "other": bybit_pay.PREFIX + "d"*64,
               "unrelated": "bybit-transaction_log:earn"})
    app = console_app()
    key = bybit_pay.KEY + "c"*64
    async with client(app, signed_in=False) as c:
        assert (await c.get(BASE + "/evidence/" + key)).status_code == 401
    async with client(app) as c:
        page = (await c.get(URL)).json()
        item, = page["items"]
        assert item["id"] == key and item["source"] == "Bybit Pay"
        assert item["kind"] == "unknown" and item["classification"] == "unverified"
        assert item["currency"] == "USDT" and Decimal(item["amount"]) == Decimal("7.125")
        assert await st.rows(ledger.STORE) == []
        assert not await st.rows(bybit_sync.STORE)
        assert (await c.get(BASE + "/evidence/" + key)).status_code == 200
        assert (await c.get(BASE + "/evidence/" + bybit_pay.KEY + "d"*64)).status_code == 404
        payload = {"kind": "expense", "amount": "7.125", "title": "Fixture verified",
                   "day": "2026-01-01", "account": "Bybit", "currency": "USDT", "rev": 0,
                   "payer": "self", "account_owner": "self"}
        assert (await c.post(BASE + "/" + key, json={**payload, "currency": "VND"})).status_code == 422
        assert (await c.post(BASE + "/" + key, json={**payload, "amount": "7.5"})).status_code == 422
        assert (await c.post(BASE + "/" + key, json={**payload, "payer": "unknown"})).status_code == 422
        assert await st.rows(ledger.STORE) == []  # mere reading and invalid review change nothing
        assert (await c.post(BASE + "/" + key, json=payload)).status_code == 200
        assert not (await c.get(URL)).json()["items"]  # native explicit owner decision only once
        saved, = await st.rows(ledger.STORE)
        assert saved["source"] == "Bybit Pay" and saved["proof"] == bybit_pay.PREFIX + "c"*64
        assert (await c.post(BASE + "/" + key, json=payload)).status_code == 409
        assert (await c.post(BASE + "/" + key + "/undo", json={"rev": 1})).status_code == 200
        assert [i["id"] for i in (await c.get(URL)).json()["items"]] == [key]
        monkeypatch.setattr(bybit, "account_scope", lambda: "d"*64)
        assert (await c.get(BASE + "/evidence/" + key)).status_code == 404
        assert not (await c.get(URL)).json()["items"]
    assert len(await sql(sqlite_db, "SELECT id FROM fin_transactions")) == 3
