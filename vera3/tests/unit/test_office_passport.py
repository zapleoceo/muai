"""Паспорт v3: hello v3, office_report, журнал 14 дней, группы по аккаунтам в сводке."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from sqlalchemy import select
from vera_mcp import office_executor_tools as tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_mcp.office_passport_types import (
    AccountClaim,
    Hardware,
    LimitWindow,
    ModelClaim,
    WorkItem,
)
from vera_shared.db.models_office_registry import (
    OfficeExecutorReportRow,
    OfficeExecutorRow,
)
from vera_shared.office.registry import registry_repo
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
RESET = datetime(2026, 12, 24, 20, tzinfo=UTC)


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _session(label: str, email: str, reset: datetime = RESET) -> dict:
    issued = await register_instance(principal="claude", label=label)
    await tools.office_hello(
        _ctx("claude"), issued["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5", effort="high"),
        plan="Max", provider_account=AccountClaim(provider="anthropic", label=email),
        hardware=Hardware(name="acer", os="Windows 11", ram_gb=32, npu="Intel NPU"))
    now = datetime.now(UTC)
    await tools.office_report(
        _ctx("claude"), issued["instance"], limits_source="get_usage",
        limits=[LimitWindow(window="5-hour limit", percent_used=74, resets_at=reset, measured_at=now),
                LimitWindow(window="Weekly · all models", percent_used=33, measured_at=now)],
        work=[WorkItem(task_id="a1", subagents=1)])
    return issued


async def test_v3_hello_and_report_store_passport(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")
    issued = await _session("A", "first@example.invalid")
    async with sqlite_db() as s:
        row = await s.get(OfficeExecutorRow, issued["instance_id"])
        reports = (await s.scalars(select(OfficeExecutorReportRow))).all()
    assert row.account == "claude" and row.account_label == "first@example.invalid"
    assert row.plan == "Max" and row.model == {"declared": "opus-5.5", "effort": "high"}
    assert row.hardware["npu"] == "Intel NPU" and row.limits_source == "get_usage"
    assert [w["window"] for w in row.limits] == ["5-hour limit", "Weekly · all models"]
    assert row.limits_measured_at is not None and row.work == [{"task_id": "a1", "subagents": 1}]
    assert len(reports) == 1 and reports[0].body["account"]["label"] == "first@example.invalid"


async def test_report_without_limits_keeps_profile_and_prunes_old(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")
    issued = await _session("A", "first@example.invalid")
    async with sqlite_db() as s:
        registry_repo.add_report(s, issued["instance_id"], utc_naive_now() - timedelta(days=15), {})
        await s.commit()
    await tools.office_report(_ctx("claude"), issued["instance"])
    async with sqlite_db() as s:
        row = await s.get(OfficeExecutorRow, issued["instance_id"])
        reports = (await s.scalars(select(OfficeExecutorReportRow))).all()
    assert row.account_label == "first@example.invalid" and row.plan == "Max"
    assert row.limits is None and row.limits_source == "unknown"
    assert len(reports) == 2


async def test_v1_and_v2_clients_unchanged(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")
    old = await register_instance(principal="claude")
    legacy = await tools.office_hello(_ctx("claude"), old["instance"], "shell", "box")
    assert legacy["ok"] and not legacy["account_checked"]
    v2 = await register_instance(principal="claude")
    checked = await tools.office_hello(_ctx("claude"), v2["instance"], "shell", "box",
                                       account="claude", registration_version=2)
    assert checked["account_checked"]
    async with sqlite_db() as s:
        row = await s.get(OfficeExecutorRow, v2["instance_id"])
    assert row.account_label is None and row.limits is None


async def test_overview_groups_two_accounts_with_limits(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")
    await _session("A", "first@example.invalid")
    await _session("B", "second@example.invalid", RESET + timedelta(hours=1))
    async with client(console_app()) as api:
        response = await api.get("/console/api/overview")
    rows = response.json()["registrations"]
    labels = {r["label"]: r["passport"] for r in rows}
    assert labels["A"]["account_label"] == "first@example.invalid"
    assert labels["B"]["account_label"] == "second@example.invalid"
    five = next(w for w in labels["B"]["limits"] if w["window"] == "5-hour limit")
    assert five["percent_used"] == 74 and five["resets_at"].startswith("2026-12-24T21:00")
    assert labels["A"]["plan"] == "Max" and labels["A"]["hardware"]["ram_gb"] == "32"
    assert all(r["configured_model"] == "opus-5.5" for r in rows)
