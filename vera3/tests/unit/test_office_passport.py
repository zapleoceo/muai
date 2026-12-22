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
    OfficeExecutorEventRow,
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


PASSPORT_COLUMNS = ("plan", "account_label", "account_provider", "model", "hardware",
                    "limits", "limits_source", "limits_measured_at", "work")
HELLO_KEYS = {"ok", "executor_id", "epoch", "status", "tier", "capabilities", "ready_ttl_s",
              "projects_verified", "account_checked", "rules"}


async def _hello_event(sqlite_db, executor_id: str) -> dict:
    async with sqlite_db() as s:
        row = await s.get(OfficeExecutorRow, executor_id)
        event = (await s.scalars(select(OfficeExecutorEventRow).where(
            OfficeExecutorEventRow.executor_id == executor_id))).one()
    return {"row": row, "event": event}


async def test_v1_and_v2_clients_unchanged(sqlite_db, monkeypatch):
    """v1/v2 — ответ, событие и строка такие же, как на master до A1; паспорт не трогается."""
    monkeypatch.setenv(tools.ENV, "claude")
    old = await register_instance(principal="claude")
    legacy = await tools.office_hello(_ctx("claude"), old["instance"], "shell", "box")
    v2 = await register_instance(principal="claude")
    checked = await tools.office_hello(_ctx("claude"), v2["instance"], "shell", "box",
                                       account="claude", registration_version=2)
    for reply, flag in ((legacy, False), (checked, True)):
        assert set(reply) == HELLO_KEYS and reply["ok"] and reply["status"] == "enrolling"
        assert reply["account_checked"] is flag and reply["capabilities"] == []
        assert reply["projects_verified"] == []
    for issued, flag in ((old, False), (v2, True)):
        got = await _hello_event(sqlite_db, issued["instance_id"])
        assert got["event"].kind == "hello" and got["event"].data == {
            "epoch": issued["epoch"], "runtime": "shell", "claimed_projects": [],
            "account_checked": flag}
        assert all(getattr(got["row"], name) is None for name in PASSPORT_COLUMNS)


async def test_v3_empty_passport_is_accepted_but_incomplete(sqlite_db, monkeypatch):
    """v3 без паспорта принимается, но помечен неполным; не ready — test_office_passport_gate."""
    monkeypatch.setenv(tools.ENV, "claude")
    issued = await register_instance(principal="claude", label="E")
    reply = await tools.office_hello(_ctx("claude"), issued["instance"], "claude-code", "acer",
                                     account="claude", registration_version=3)
    assert set(reply) == HELLO_KEYS | {"passport_complete", "next_step"} and reply["account_checked"]
    assert reply["next_step"] == "office_report"
    assert reply["passport_complete"] is False and reply["status"] == "enrolling"
    got = await _hello_event(sqlite_db, issued["instance_id"])
    assert got["event"].data["registration_version"] == 3
    assert all(getattr(got["row"], name) is None for name in PASSPORT_COLUMNS)
    async with client(console_app()) as api:
        response = await api.get("/console/api/overview")
    row = next(r for r in response.json()["registrations"] if r["label"] == "Acer · E")
    assert row["account"] == "claude" and row["status"] == "enrolling"
    assert row["passport"]["account_key"] is None and row["passport"]["limits"] is None


async def test_overview_groups_two_accounts_with_limits(sqlite_db, monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")
    await _session("A", "first@example.invalid")
    await _session("B", "second@example.invalid", RESET + timedelta(hours=1))
    async with client(console_app()) as api:
        response = await api.get("/console/api/overview")
    rows = response.json()["registrations"]
    assert {r["label"] for r in rows} == {"Claude Opus 5.5 · Acer · A", "Claude Opus 5.5 · Acer · B"}
    labels = {r["raw_label"]: r["passport"] for r in rows}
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
    passports = {r["raw_label"]: r["passport"] for r in response.json()["registrations"]}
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
