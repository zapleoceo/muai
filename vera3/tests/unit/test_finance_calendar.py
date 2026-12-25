"""Forecasts never count as received and use only confirmed, personal ledger data."""
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

import pytest
from dashboard.console.finance import calendar_api
from dashboard.console.finance.calendar_api import build_forecast


def credit(day, amount="100", title="Оплата", **kw):
    return {"id": day + title, "kind": "income", "day": day, "amount": amount, "title": title,
            "currency": "USD", "account": "Test", **kw}


def test_salary_range_and_actual_confirmation():
    data = [credit("2026-01-10", "100", "Зарплата"), credit("2026-02-11", "120", "Зарплата")]
    [entry] = build_forecast(data, "2026-03", date(2026, 3, 1))["incomes"]
    assert (entry["day"], entry["start"], entry["end"]) == ("2026-03-10", "2026-03-08", "2026-03-12")
    assert (entry["status"], entry["amount"], entry["min"], entry["max"]) == ("forecast", None, "100", "120")
    [entry] = build_forecast(data, "2026-03", date(2026, 3, 13))["incomes"]
    assert entry["status"] == "awaiting_evidence"
    data.append(credit("2026-03-13", "138", "Зарплата"))
    [entry] = build_forecast(data, "2026-03", date(2026, 3, 13))["incomes"]
    assert (entry["status"], entry["amount"]) == ("received", "138")


def test_no_guess_from_unknown_sources_and_single_deposits():
    data = [credit("2026-01-05"), credit("2026-02-06"),
            credit("2026-03-02", title="Удержание", classification="hold"),
            credit("2026-03-02", title="Чужое", account_owner="other"),
            credit("2026-03-02", title="Отменено", reopened=True)]
    [entry] = build_forecast(data, "2026-03", date(2026, 3, 8))["incomes"]
    assert entry["currency"] is None
    assert entry["min"] is None
    assert entry["category"] == "salary"


def test_three_closely_spaced_months_then_a_single_irregular_deposit():
    data = [credit("2025-12-05"), credit("2026-01-06"), credit("2026-02-04"),
            credit("2026-03-03", title="Разовый доход")]
    entries = build_forecast(data, "2026-03", date(2026, 3, 4))["incomes"]
    assert [(e["category"], e["status"]) for e in entries] == [
        ("irregular", "received"), ("regular", "forecast"), ("salary", "forecast")
    ]
    assert build_forecast([], "2026-01", date(2026, 3, 4))["incomes"] == []

@pytest.mark.asyncio
async def test_nightly_gate_and_idempotent_derived_snapshot(monkeypatch):
    snapshots = {}

    @asynccontextmanager
    async def atomic():
        yield

    async def find(store, key):
        return snapshots.get((store, key))

    async def rows(store):
        return [credit("2026-03-08", title="Зарплата")] if store == calendar_api.ledger.STORE else []

    async def put(store, key, snapshot):
        assert store != calendar_api.ledger.STORE
        snapshots[store, key] = snapshot

    for name, fn in (("atomic", atomic), ("find", find), ("rows", rows), ("put", put)):
        monkeypatch.setattr(calendar_api.st, name, fn)
    assert not await calendar_api.nightly_refresh(datetime(2026, 3, 8, 18, 59, tzinfo=UTC))
    assert await calendar_api.nightly_refresh(datetime(2026, 3, 8, 19, tzinfo=UTC))
    assert not await calendar_api.nightly_refresh(datetime(2026, 3, 8, 20, tzinfo=UTC))
    entry = snapshots["finance_calendar_snapshot", "latest"]["incomes"][0]
    assert (entry["day"], entry["status"]) == ("2026-03-08", "received")


@pytest.mark.asyncio
async def test_get_uses_current_data_without_replaying_nightly_snapshot(monkeypatch):
    async def rows(store):
        return [credit("2026-03-11", "138", "Зарплата")] if store == calendar_api.ledger.STORE else []

    async def find(store, key):
        return {"month": "2026-03", "as_of_day": "2026-03-10",
                "incomes": [{"status": "forecast", "amount": None}]}

    monkeypatch.setattr(calendar_api.st, "rows", rows)
    monkeypatch.setattr(calendar_api.st, "find", find)
    monkeypatch.setattr(calendar_api.ledger, "today", lambda: date(2026, 3, 11))
    result = await calendar_api.get_calendar("2026-03")
    assert result["nightly_as_of_day"] == "2026-03-10"
    assert result["incomes"][0]["status"] == "received"
    assert result["incomes"][0]["amount"] == "138"


@pytest.mark.asyncio
async def test_tick_opt_in_and_retry_without_touching_studio_flag(monkeypatch):
    calls = []
    times = iter((10, 11, 310))

    async def refresh():
        calls.append(1)
        if len(calls) == 1:
            raise OSError

    monkeypatch.setattr(calendar_api, "_next_check", 0)
    monkeypatch.setattr(calendar_api, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(times))}))
    monkeypatch.setattr(calendar_api, "nightly_refresh", refresh)
    monkeypatch.delenv(calendar_api._NIGHTLY_FLAG, raising=False)
    await calendar_api.nightly_tick()
    assert calls == []
    monkeypatch.setenv(calendar_api._NIGHTLY_FLAG, "1")
    await calendar_api.nightly_tick()
    await calendar_api.nightly_tick()
    assert len(calls) == 1
    await calendar_api.nightly_tick()
    assert len(calls) == 2
