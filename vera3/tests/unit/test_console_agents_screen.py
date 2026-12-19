"""A3: экран «Агенты» — группы по аккаунтам, пульс, паспорт, карточка диспетчера; только чтение."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from dashboard.console import agents_screen as screen
from sqlalchemy import select, update
from vera_mcp import office_executor_tools as tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_mcp.office_passport_types import (
    AccountClaim,
    Hardware,
    LimitWindow,
    ModelClaim,
    WorkItem,
)
from vera_shared.db.models_inbox import InboxAttemptRow, InboxItemRow
from vera_shared.db.models_office_registry import (
    OfficeExecutorReportRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room import tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
RESET = datetime(2026, 12, 24, 20, tzinfo=UTC)
URL = "/console/api/agents"


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _session(label, email, *, reset=RESET, provider="anthropic", work=1):
    issued = await register_instance(principal="claude", label=label)
    await tools.office_hello(
        _ctx("claude"), issued["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5", effort="high"),
        plan="Max", provider_account=AccountClaim(provider=provider, label=email),
        hardware=Hardware(name="acer", os="Windows 11", ram_gb=32))
    now = datetime.now(UTC)
    await tools.office_report(
        _ctx("claude"), issued["instance"], limits_source="get_usage",
        limits=[LimitWindow(window="5-hour limit", percent_used=74, resets_at=reset, measured_at=now)],
        work=[WorkItem(task_id=f"t{i}", subagents=2) for i in range(work)])
    return issued


@pytest.fixture(autouse=True)
def _executor_tools(monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")


async def _get(path=URL, **kw):
    async with client(console_app(), **kw) as api:
        return await api.get(path)


async def test_agents_screen_owner_only(sqlite_db):
    anonymous = await _get(signed_in=False)
    assert anonymous.status_code == 401
    assert (await _get()).status_code == 200
    async with client(console_app()) as api:
        assert (await api.post(URL)).status_code == 405
        assert (await api.put(URL)).status_code == 405


async def test_agents_grouped_by_account_with_model_limits_state(sqlite_db):
    await _session("A", "first@example.invalid", work=2)
    await _session("B", "first@example.invalid")
    await _session("C", "second@example.invalid", provider="openai")
    body = (await _get()).json()
    keys = [g["key"] for g in body["accounts"]]
    assert sorted(keys) == ["provider:anthropic:first@example.invalid",
                            "provider:openai:second@example.invalid"]
    first = next(g for g in body["accounts"] if g["label"] == "first@example.invalid")
    assert first["plan"] == "Max" and first["limits_source"] == "get_usage"
    assert len(first["sessions"]) == 2 and first["windows"][0]["percent_used"] == 74
    assert first["windows"][0]["mismatch"] is False
    s = max(first["sessions"], key=lambda x: x["cards_in_work"])
    assert (s["model"], s["effort"], s["machine"], s["cards_in_work"], s["subagents"]) == (
        "opus-5.5", "high", "acer", 2, 4)
    assert s["passport_complete"] is True and s["stale"] is False and s["alive"] is True
    assert body["counters"] == {"total": 3, "alive": 3, "busy": 3, "unassigned_cards": 0}


async def test_reset_mismatch_between_sessions_of_one_account(sqlite_db):
    await _session("A", "same@example.invalid")
    await _session("B", "same@example.invalid", reset=RESET + timedelta(hours=1))
    group, = (await _get()).json()["accounts"]
    assert group["windows"][0]["mismatch"] is True


async def test_agents_screen_exposes_no_secrets(sqlite_db):
    issued = await register_instance(principal="claude", label="S", client_info={
        "executor_model": "opus-5.5", "token": "sk-live-SECRET123", "authorization": "Bearer abc.def"})
    await _session("T", "owner@example.invalid")
    text = (await _get()).text
    for forbidden in ("sk-live-SECRET123", "Bearer abc", issued["instance"], issued["instance_id"],
                      "token", "authorization", "handle", "client_info", "challenge"):
        assert forbidden not in text


async def test_empty_passport_is_shown_as_incomplete(sqlite_db):
    await register_instance(principal="claude", label="bare")
    group, = (await _get()).json()["accounts"]
    assert group["key"] is None and group["windows"] == []
    row, = group["sessions"]
    assert row["passport_complete"] is False and row["stale"] is True and row["reported_at"] is None
    assert row["passport_missing"] == ["account", "plan", "model", "hardware", "limits", "report"]
    assert row["model"] is None and row["cards_in_work"] == 0


async def test_agents_screen_survives_missing_data(sqlite_db, monkeypatch):
    empty = await _get()
    body = empty.json()
    assert empty.status_code == 200 and body["accounts"] == [] and body["counters"]["total"] == 0
    d = body["dispatcher"]
    assert d["available"] is True and d["alive"] is None and d["model"] is None
    assert d["total"] == 0 and d["share_pct"] is None and d["errors"] == []

    async def broken(*_a):
        raise RuntimeError("таблицы нет")
    monkeypatch.setattr(screen, "dispatcher_card", broken)
    await _session("A", "ok@example.invalid")
    resp = await _get()
    assert resp.status_code == 200 and resp.json()["dispatcher"]["available"] is False
    assert resp.json()["counters"]["total"] == 1


async def test_malformed_self_report_does_not_break(sqlite_db):
    issued = await _session("A", "ok@example.invalid")
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == issued["instance_id"])
                        .values(work={"not": "a list"}, limits=[1, "x", {"window": 7}]))
        await s.commit()
    row = (await _get()).json()["accounts"][0]["sessions"][0]
    assert row["cards_in_work"] == 0 and row["subagents"] == 0


async def test_lost_pulse_means_not_alive_after_60_seconds(sqlite_db):
    issued = await _session("A", "ok@example.invalid")

    async def age(seconds):
        past = utc_naive_now() - timedelta(seconds=seconds)
        async with sqlite_db() as s:
            await s.execute(update(RoomLeaseInstanceRow).where(
                RoomLeaseInstanceRow.instance_id == issued["instance_id"]).values(last_seen_at=past))
            await s.execute(update(OfficeExecutorRow).where(
                OfficeExecutorRow.executor_id == issued["instance_id"]).values(last_seen_at=past))
            await s.commit()
        return (await _get()).json()

    assert (await age(50))["accounts"][0]["sessions"][0]["alive"] is True
    body = await age(70)
    assert body["accounts"][0]["sessions"][0]["alive"] is False
    assert body["counters"]["alive"] == 0 and body["counters"]["busy"] == 0
    assert body["pulse_ttl_s"] == 60


async def test_report_older_than_30_minutes_is_stale(sqlite_db):
    issued = await _session("A", "ok@example.invalid")
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorReportRow).where(
            OfficeExecutorReportRow.executor_id == issued["instance_id"])
            .values(at=utc_naive_now() - timedelta(minutes=31)))
        await s.commit()
    assert (await _get()).json()["accounts"][0]["sessions"][0]["stale"] is True


async def test_unassigned_cards_counted(sqlite_db):
    await tasks.claim(room="main", task_id="free-1", agent="x", lease_seconds=60, title="свободная")
    await tasks.release(room="main", task_id="free-1", agent="x", fencing_token=1, status="open")
    await tasks.claim(room="main", task_id="held-1", agent="y", lease_seconds=900, title="занятая")
    async with sqlite_db() as s:
        assert await s.get(RoomTaskRow, ("main", "free-1")) is not None
    assert (await _get()).json()["counters"]["unassigned_cards"] == 1


async def test_dispatcher_card_numbers(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as s:
        def item(n, wait, status="decided"):
            return InboxItemRow(source_kind="mail", source_ref=f"r{n}", status=status,
                                received_at=now - timedelta(minutes=10),
                                decided_at=None if wait is None else
                                now - timedelta(minutes=10) + timedelta(seconds=wait))
        s.add_all([item(1, 5), item(2, 10), item(3, 40), item(4, None, "new"),
                   InboxItemRow(source_kind="mail", source_ref="fresh", status="new",
                                received_at=now - timedelta(seconds=3))])
        await s.flush()
        ids = [i.id for i in (await s.scalars(select(InboxItemRow))).all()]
        first, third = ids[0], ids[2]
        s.add_all([
            InboxAttemptRow(item_id=first, n=1, queue="q", model="m-good", outcome="ok", at=now),
            InboxAttemptRow(item_id=third, n=1, queue="q", provider="p", model="m-bad",
                            outcome="error", error_kind="timeout", at=now - timedelta(minutes=9))])
        await s.commit()
    d = (await _get()).json()["dispatcher"]
    assert d["queue"] == 2 and d["total"] == 4 and d["within"] == 2 and d["share_pct"] == 50.0
    assert d["p50_s"] == 10.0 and d["p90_s"] == 40.0
    assert d["misses"] == {"timeout": 1, "undecided": 1}
    assert d["model"] == "m-good" and d["alive"] is None and d["pulse_source"] == "inbox_attempts"
    assert [e["error_kind"] for e in d["errors"]] == ["timeout"]
    assert "outcome" not in d["errors"][0] and "error_body" not in d["errors"][0]


async def test_mixed_aware_and_naive_times_do_not_break_the_endpoint(sqlite_db):
    a = await _session("A", "same@example.invalid")
    b = await _session("B", "same@example.invalid")
    c = await _session("C", "same@example.invalid")
    windows = {
        a["instance_id"]: [{"window": "5h", "percent_used": 10, "resets_at": "2026-12-24T20:00:00+00:00",
                            "measured_at": "2026-12-19T09:00:00+00:00"}],
        b["instance_id"]: [{"window": "5h", "percent_used": 20, "resets_at": "2026-12-24T20:00:30",
                            "measured_at": "2026-12-19T09:30:00"}],
        c["instance_id"]: [{"window": "5h", "percent_used": 30, "resets_at": "2026-12-24T23:00:00+03:00",
                            "measured_at": None}, {"window": "week"}],
    }
    async with sqlite_db() as s:
        for ident, limits in windows.items():
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(limits=limits, limits_measured_at=datetime(2026, 12, 19, 8, 0)))
        await s.commit()
    response = await _get()
    assert response.status_code == 200
    group, = response.json()["accounts"]
    five = next(w for w in group["windows"] if w["window"] == "5h")
    assert five["percent_used"] == 20 and five["mismatch"] is False
    assert any(w["window"] == "week" for w in group["windows"])


async def test_reset_mismatch_detected_across_aware_and_naive(sqlite_db):
    a = await _session("A", "same@example.invalid")
    b = await _session("B", "same@example.invalid")
    async with sqlite_db() as s:
        for ident, reset in ((a["instance_id"], "2026-12-24T20:00:00+00:00"),
                             (b["instance_id"], "2026-12-24T21:00:00")):
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(limits=[{"window": "5h", "resets_at": reset}]))
        await s.commit()
    group, = (await _get()).json()["accounts"]
    assert group["windows"][0]["mismatch"] is True


async def test_stale_report_does_not_count_cards_in_work(sqlite_db):
    issued = await _session("A", "ok@example.invalid", work=2)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorReportRow).where(
            OfficeExecutorReportRow.executor_id == issued["instance_id"])
            .values(at=utc_naive_now() - timedelta(minutes=45)))
        await s.commit()
    body = (await _get()).json()
    row = body["accounts"][0]["sessions"][0]
    assert row["stale"] is True and row["cards_in_work"] == 0 and row["subagents"] == 0
    assert body["counters"]["busy"] == 0


async def test_report_of_previous_epoch_is_not_used(sqlite_db):
    issued = await _session("A", "ok@example.invalid")
    await register_instance(principal="claude", resume=issued["instance"])
    row = (await _get()).json()["accounts"][0]["sessions"][0]
    assert row["reported_at"] is None and row["stale"] is True and row["cards_in_work"] == 0


async def _misses(sqlite_db, attempts_by_item):
    now = utc_naive_now()
    async with sqlite_db() as s:
        items = []
        for ref, wait in (("slow", 40), ("failed", 50), ("order", 60)):
            row = InboxItemRow(source_kind="mail", source_ref=ref, status="decided",
                               received_at=now - timedelta(minutes=10),
                               decided_at=now - timedelta(minutes=10) + timedelta(seconds=wait))
            s.add(row)
            items.append(row)
        await s.flush()
        for row in items:
            for n, outcome, kind in attempts_by_item.get(row.source_ref, ()):
                s.add(InboxAttemptRow(item_id=row.id, n=n, outcome=outcome, error_kind=kind,
                                      at=now - timedelta(minutes=9)))
        await s.commit()
    return (await _get()).json()["dispatcher"]["misses"]


async def test_dispatcher_miss_reasons_slow_failed_and_first_attempt(sqlite_db):
    misses = await _misses(sqlite_db, {
        "failed": [(1, "error", None)],
        # по алфавиту раньше «auth», но первая по номеру — «timeout»
        "order": [(2, "error", "auth"), (1, "error", "timeout"), (3, "ok", None)]})
    assert misses == {"slow": 1, "failed": 1, "timeout": 1}


async def _rehello(issued, email, provider="anthropic"):
    """Повторный hello v3 после resume: новая эпоха, того же экземпляра, без нового отчёта."""
    resumed = await register_instance(principal="claude", resume=issued["instance"])
    await tools.office_hello(
        _ctx("claude"), resumed["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5", effort="high"), plan="Max",
        provider_account=AccountClaim(provider=provider, label=email),
        hardware=Hardware(name="acer", os="Windows 11", ram_gb=32))
    return resumed


async def test_reregistration_does_not_inherit_report_of_previous_registration(sqlite_db):
    issued = await _session("A", "ok@example.invalid", work=2)
    before = (await _get()).json()["accounts"][0]["sessions"][0]
    assert before["reported_at"] is not None and before["cards_in_work"] == 2
    resumed = await _rehello(issued, "ok@example.invalid")
    assert resumed["instance_id"] == issued["instance_id"]
    after = (await _get()).json()["accounts"][0]["sessions"][0]
    # реестр и экземпляр на одной эпохе, но отчёт был до новой регистрации
    assert after["reported_at"] is None and after["stale"] is True
    assert after["cards_in_work"] == 0 and after["subagents"] == 0
    assert "report" in after["passport_missing"] and after["passport_complete"] is False
    await tools.office_report(
        _ctx("claude"), resumed["instance"], limits_source="get_usage",
        limits=[LimitWindow(window="5-hour limit", percent_used=5, measured_at=datetime.now(UTC))],
        work=[WorkItem(task_id="n1", subagents=1)])
    fresh = (await _get()).json()["accounts"][0]["sessions"][0]
    assert fresh["reported_at"] is not None and fresh["cards_in_work"] == 1 and fresh["stale"] is False


async def test_same_account_key_of_different_providers_is_not_merged(sqlite_db):
    a = await _session("A", "same@example.invalid", provider="anthropic")
    b = await _session("B", "same@example.invalid", provider="openai")
    async with sqlite_db() as s:
        for ident, used in ((a["instance_id"], 11), (b["instance_id"], 99)):
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(limits=[{"window": "5h", "percent_used": used}]))
        await s.commit()
    groups = (await _get()).json()["accounts"]
    assert sorted((g["provider"], g["windows"][0]["percent_used"]) for g in groups) == [
        ("anthropic", 11), ("openai", 99)]
    assert len({g["key"] for g in groups}) == 2


async def test_group_key_with_colons_does_not_collide(sqlite_db):
    a = await _session("A", "x@example.invalid")
    b = await _session("B", "x@example.invalid")
    async with sqlite_db() as s:
        for ident, provider, label in ((a["instance_id"], "a:b", "c"), (b["instance_id"], "a", "b:c")):
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(account_provider=provider, account_label=label))
        await s.commit()
    groups = (await _get()).json()["accounts"]
    assert len(groups) == 2 and len({g["key"] for g in groups}) == 2
