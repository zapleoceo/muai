"""Owner subscription limits are optional, local and bound to one verified login."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console import broker_resources as api
from vera_shared.office.executors.broker_account_store import StoredAccount
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow

NOW = datetime.now(UTC)
LOGIN = ("codex", "owner")
FRESH = BrokerQuotaWindow("5h", 0.0, (NOW + timedelta(hours=1)).isoformat(), NOW.isoformat())
ACCOUNT = BrokerAccount("owner", quota_windows=(FRESH,), fingerprint="12" * 8)
ROW = StoredAccount("broker-codex", "instance", LOGIN, ACCOUNT, NOW)


@pytest.mark.parametrize("row", [
    replace(ROW, login=("claude", "owner")), replace(ROW, last_account=None),
    replace(ROW, last_account=replace(ACCOUNT, account_id="other")),
    replace(ROW, last_account=replace(ACCOUNT, fingerprint=None)),
    replace(ROW, capacity_at=NOW - timedelta(minutes=2)),
])
def test_no_unverified_measurements(row):
    assert api._windows(LOGIN, [row], NOW) == []


def test_conflicting_identities_never_share_limits():
    other = replace(ROW, last_account=replace(ACCOUNT, fingerprint="34" * 8))
    assert api._windows(LOGIN, [ROW, other], NOW) == []


@pytest.mark.parametrize("invalid", [
    replace(FRESH, measured_at=(NOW - timedelta(minutes=31)).isoformat()),
    replace(FRESH, measured_at=(NOW + timedelta(minutes=6)).isoformat()),
    replace(FRESH, resets_at=NOW.isoformat()), replace(FRESH, measured_at="bad"),
    replace(FRESH, percent_used=float("nan")), replace(FRESH, percent_used=True),
])
def test_only_current_windows(invalid):
    account = replace(ACCOUNT, quota_windows=(invalid, replace(FRESH, window="week")))
    assert api._windows(LOGIN, [replace(ROW, last_account=account)], NOW) == [
        {"window": "week", "percent_used": 0, "resets_at": FRESH.resets_at, "measured_at": FRESH.measured_at}]


@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [False, True])
async def test_local_quota_enrichment_preserves_logins(sqlite_db, monkeypatch, offline):
    data = {"accounts": [{"provider": provider, "account_id": "owner", "state": "ok"}
                         for provider in ("codex-sub", "claude-sub", "opencode-sub")]}
    relay = AsyncMock(return_value=data)
    monkeypatch.setattr(api, "_relay", relay)
    now = datetime.now(UTC)
    reading = replace(FRESH, measured_at=now.isoformat(), resets_at=(now + timedelta(hours=2)).isoformat())
    row = replace(ROW, capacity_at=now, last_account=replace(ACCOUNT, quota_windows=(reading,)))
    stored = AsyncMock(side_effect=TimeoutError if offline else None, return_value={"broker": row})
    monkeypatch.setattr(api, "read_broker_accounts", stored)
    codex, claude, go = (await api.subscriptions())["accounts"]
    relay.assert_awaited_once_with("subscriptions", "GET", "/subscriptions")
    assert codex["quota_windows"] == ([] if offline else api._windows(LOGIN, [row], now))
    assert bool(codex["quota_windows"]) is not offline
    assert claude["quota_windows"] == [] and "quota_windows" not in go
    assert "fingerprint" not in str(data) and "instance" not in str(data)
