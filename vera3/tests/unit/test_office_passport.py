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


async def _session(label: str, email: str, reset: datetime = RESET,
                   provider: str = "anthropic") -> dict:
    issued = await register_instance(principal="claude", label=label)
    await tools.office_hello(
        _ctx("claude"), issued["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5", effort="high"),
        plan="Max", provider_account=AccountClaim(provider=provider, label=email),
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
    assert len(reports) == 1 and reports[0].body["account"] == {
        "provider": "anthropic", "label": "first@example.invalid"}
    assert reports[0].body["plan"] == "Max" and reports[0].body["model"]["declared"] == "opus-5.5"


async def test_partial_report_row_is_full_snapshot(sqlite_db, monkeypatch):
    """Строка журнала — снимок: частичный отчёт несёт уже известный профиль и свои поля."""
    monkeypatch.setenv(tools.ENV, "claude")
    issued = await _session("A", "first@example.invalid")
    await tools.office_report(_ctx("claude"), issued["instance"], plan="Max 20x",
                              work=[WorkItem(task_id="a2")])
    async with sqlite_db() as s:
        reports = (await s.scalars(select(OfficeExecutorReportRow)
                                   .order_by(OfficeExecutorReportRow.id))).all()
    last = reports[-1].body
    assert last["account"] == {"provider": "anthropic", "label": "first@example.invalid"}
    assert last["plan"] == "Max 20x" and last["model"] == {"declared": "opus-5.5", "effort": "high"}
    assert last["hardware"]["name"] == "acer" and last["work"] == [{"task_id": "a2", "subagents": 0}]
    assert last["limits"] is None and last["limits_source"] == "unknown"
    assert reports[0].body["plan"] == "Max"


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


async def test_same_email_at_two_providers_stays_two_accounts(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")
    first = await _session("A", "same@example.invalid")
    second = await _session("B", "same@example.invalid", RESET + timedelta(hours=3), provider="openai")
    async with sqlite_db() as s:
        rows = [await s.get(OfficeExecutorRow, i["instance_id"]) for i in (first, second)]
    assert [(r.account_provider, r.account_label) for r in rows] == [
        ("anthropic", "same@example.invalid"), ("openai", "same@example.invalid")]
    async with client(console_app()) as api:
        response = await api.get("/console/api/overview")
    passports = {r["label"]: r["passport"] for r in response.json()["registrations"]}
    assert passports["A"]["account_key"] == "anthropic:same@example.invalid"
    assert passports["B"]["account_key"] == "openai:same@example.invalid"
    assert passports["A"]["account_label"] == passports["B"]["account_label"]


async def test_new_account_label_replaces_provider_too(sqlite_db, monkeypatch):
    """Аккаунт — пара провайдер + email: новый email без провайдера не наследует старого."""
    monkeypatch.setenv(tools.ENV, "claude")
    issued = await _session("A", "first@example.invalid")
    await tools.office_report(_ctx("claude"), issued["instance"],
                              provider_account=AccountClaim(label="other@example.invalid"))
    async with sqlite_db() as s:
        row = await s.get(OfficeExecutorRow, issued["instance_id"])
    assert (row.account_provider, row.account_label) == (None, "other@example.invalid")
