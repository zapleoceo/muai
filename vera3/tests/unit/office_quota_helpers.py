"""Stored subscription reports for tests proving that Office does not predict consumption."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from test_office_self_pickup import _card
from vera_shared.db.models_office_registry import (
    OfficeExecutorRow,
)
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

MARK = "a1" * 8

def _at(**delta):
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()

def _windows(used=20.0, week=10.0, *, ago=1, label="5-hour limit", week_label="week"):
    return [{"window": label, "percent_used": used, "resets_at": _at(hours=2), "measured_at": _at(minutes=-ago)},
            {"window": week_label, "percent_used": week, "resets_at": _at(days=3), "measured_at": _at(minutes=-ago)}]


def _held(key, handle, holder="dot", **fields):
    return _card(key, **{"status": "in_progress", "lease_holder": holder,
                         "holder_instance": handle and handle.split("~")[0], "holder_epoch": handle and 1,
                         "lease_until": utc_naive_now() + timedelta(hours=1)} | fields)


def _broker_account(name, used, mark=MARK, ago=1):
    windows = tuple(BrokerQuotaWindow(w["window"], w["percent_used"], w["resets_at"], w["measured_at"])
                    for w in _windows(used, label="5h", ago=ago))
    return asdict(BrokerAccount(name, quota_windows=windows, fingerprint=mark))

async def _servers(db, second=MARK, answered=0, used=40.0, ago=1):
    """Two names of one Claude subscription, as in production, unless the second mark differs."""
    found = []
    for principal, name, mark in (("broker-claude", "owner", MARK), ("broker-claude2", "claude-2", second)):
        handle = (await register_instance(principal=principal))["instance"]
        async with db() as s:
            row = await s.get(RoomLeaseInstanceRow, handle.split("~")[0])
            row.client_info = {ACCOUNT_KEY: {
                "epoch": row.epoch, "login": ["claude", name], "answered_at": _at(seconds=-answered),
                "account": _broker_account(name, used, mark, ago)}}
            s.add(OfficeExecutorRow(executor_id=row.instance_id, principal=principal, machine="",
                                    runtime="aibroker-claude", epoch=row.epoch))
        found.append(handle)
    return found


