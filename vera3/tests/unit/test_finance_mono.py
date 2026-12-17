"""Synthetic credentials and statements only. No bank access."""
import json
from datetime import date, datetime

import pytest
from console_kit import client, console_app
from dashboard.console.finance import balances, ledger, mono, mono_sync
from dashboard.console.studio_team import state as st

pytestmark = pytest.mark.asyncio
BASE = "/console/api/finance/mono"
CONNECT = BASE + "/connect"
PAYLOAD = {"owner": "self", "consent": True, "token": "synthetic-for-unit-test-only", "since": "2026-01-01"}
NOW = int(datetime(2026, 1, 8, 12, tzinfo=st.TZ).timestamp())


@pytest.fixture
def bank(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "z"*40)
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 8))
    monkeypatch.setattr(mono_sync, "time", type("Clock", (), {"time": staticmethod(lambda: NOW)}))
    calls = []

    async def fake(token, path):
        calls.append(path)
        if path == "client-info":
            return {"clientId": token[-3:], "accounts": [
                {"id": "first", "currencyCode": 980, "balance": 750, "creditLimit": 1000,
                 "maskedPan": ["123456******1234", "123456******9876"]}]}
        assert path.startswith("statement/first/")
        sample = [{"id": "A", "time": NOW - 86400, "amount": -250, "balance": 750, "description": "Переказ"},
                {"id": "A", "time": NOW - 86400, "amount": -250, "balance": 750, "description": "Переказ"},
                {"id": "B", "time": NOW - 86450, "amount": 1000, "balance": 1000, "hold": True}]

        return [item for item in sample if item["time"] >= int(path.split("/")[-2])]

    monkeypatch.setattr(mono, "_get", fake)
    return calls


async def test_auth_consent_and_rejection(sqlite_db, bank):
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(BASE)).status_code == 401
        assert (await c.post(CONNECT, json=PAYLOAD)).status_code == 401
    async with client(app) as c:
        assert (await c.post(CONNECT, json=PAYLOAD, headers={"origin": "https://bad.invalid"})).status_code == 403
        for patch in ({"consent": False}, {"owner": "other"}, {"token": "not valid"}):
            r = await c.post(CONNECT, json={**PAYLOAD, **patch})
            assert r.status_code == 422 and PAYLOAD["token"] not in r.text
        assert not bank
        assert (await c.post(CONNECT, json=PAYLOAD)).status_code == 200
        assert (await c.post(CONNECT, json=PAYLOAD)).status_code == 429
        assert (await c.post(CONNECT, json={**PAYLOAD, "owner": "mother"})).status_code == 409


async def test_two_owners_and_no_double_count(sqlite_db, bank):
    async with client(console_app()) as c:
        assert (await c.post(CONNECT, json=PAYLOAD)).status_code == 200
        other = {**PAYLOAD, "owner": "mother", "token": PAYLOAD["token"]+"-two"}
        assert (await c.post(CONNECT, json=other)).status_code == 200
        for name in mono.OWNERS:
            await mono_sync.tick(name, NOW)
            await mono_sync.tick(name, NOW + 5)
            await mono_sync.tick(name, NOW + 901)
        await st.put("finance_mono_extract", "test", {
            "start": "2025-11-01", "end": "2026-01-31", "owner": "self", "currency": "UAH",
            "items": [{"day": "2026-01-07", "amount": "-2.50"}, {"day": "2025-11-02", "amount": "-1.00"}]})
        result = await c.get(BASE + "?month=2026-01")
        extract, = result.json()["extracts"]
        assert extract["count"] == 2 and len(extract["items"]) == 1
        assert extract["items"][0]["possible_duplicate"]
        assert "first" not in result.text and "123456" not in result.text
        assert PAYLOAD["token"] not in result.text + json.dumps(await st.rows(mono_sync.STORE))
        for profile in result.json()["profiles"]:
            assert len(profile["accounts"]) == 1
            a = profile["accounts"][0]
            assert a["complete"] and a["net"] == "-2.50"
            assert len(a["items"]) == 2 and a["items"][0]["transfer"] and a["items"][1]["hold"]
        view = (await balances.read("2026-01"))["currencies"]["UAH"]
        assert len(view["accounts"]) == 2
        assert view["totals"][-2:] == [None, "-5.00"]
        assert all(a["estimated"][-2:] == [True, False] for a in view["accounts"])
        history_url = "/console/api/finance/history?month=2026-01"
        common = (await c.get(history_url)).json()
        assert not common["items"] and len(common["archive"]) == 4
        assert len({row["account"] for row in common["archive"]}) == 2
        assert {row["status"] for row in common["archive"]} == {"hold", "transfer_hint"}
        assert all("balance" not in row for row in common["archive"])
        assert common["extracts"] == result.json()["extracts"]
        assert (await c.get(history_url)).json() == common
        assert not (await c.get("/console/api/finance/history?month=2026-02")).json()["archive"]
        assert not await st.rows(ledger.STORE)
        assert len(bank) == 6


async def test_statement_boundary(monkeypatch, bank):
    monkeypatch.setattr(mono, "PAGE", 3)
    account = {"key": "fixture", "ref": "first"}
    rows, cursor = await mono.statement("synthetic", account, NOW - 90000, NOW)
    assert cursor == NOW - 86450 and len(rows) == 2
    with pytest.raises(ValueError):
        await mono.statement("synthetic", account, 0, NOW)
    with pytest.raises(ValueError):
        await mono.statement("synthetic", {**account, "ref": "../other"}, NOW-1, NOW)

async def test_limit_history_and_ambiguous_closing(sqlite_db, bank):
    account = {"account": "test", "currency": "UAH", "key": "test", "credit": 2500,
               "limits": {"2026-01-07": 1000}}
    one = {"day": "2026-01-07", "at": NOW - 86400, "balance": "12.00"}
    async with st.atomic():
        await mono_sync._archive(account, {"a": one})
    data = (await balances.read("2026-01"))["currencies"]["UAH"]
    assert data["totals"][6] == "2.00"
    async with st.atomic():
        await mono_sync._archive(account, {"b": {**one, "balance": "15.00"}})
    data = (await balances.read("2026-01"))["currencies"]["UAH"]
    assert data["totals"][6] is None
    assert data["accounts"][0]["values"][6] is None


async def test_resume_after_offline_month(sqlite_db, bank, monkeypatch):
    await mono_sync.connect("self", PAYLOAD["token"], date(2026, 1, 1))
    await mono_sync.tick("self", NOW)
    past = NOW + mono.WINDOW * 2 + 90
    calls = []

    async def archive(token, account, start, end):
        calls.append((start, end))
        assert end-start <= mono.WINDOW
        return {}, start-1

    monkeypatch.setattr(mono, "statement", archive)
    for delta in (0, 65, 130, 195, 260):
        await mono_sync.tick("self", past + delta)
    assert len(calls) >= 3 and calls[-1][0] < NOW
    assert all(later[0] == earlier[1] + 1 for later, earlier in zip(calls, calls[1:], strict=False))
