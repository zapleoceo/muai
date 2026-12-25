"""Private passport cadence, verified sessions and provider-independent reporting."""
from datetime import timedelta
from types import SimpleNamespace
from typing import get_args

import pytest
from dashboard.console.agents_screen import agents_screen
from sqlalchemy import func, select
from vera_mcp import (
    events_loop,
    office_rules,
    room_inbox_wait,
    room_instance_tools,
    room_passport,
    room_tools,
)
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
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.office.registry import enrollment, passport, probing
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.room import passport_poll as poll
from vera_shared.room import tasks
from vera_shared.room.lease_instances import StaleInstance
from vera_shared.room.source_kind import AGENT, HUMAN, SERVICE, writing_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def ctx(name="dot"):
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope={"mcp_client": name})))


async def test_private_poll_once_per_instance_and_half_hour(sqlite_db, monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")
    now = utc_naive_now()
    monkeypatch.setattr(poll, "utc_naive_now", lambda: now)
    with writing_as(AGENT):
        first = await room_instance_tools.room_instance_hello(ctx(), session="one")
        second = await room_instance_tools.room_executor_register(ctx(), model="Model 2", session="two")
        for reply in (first, second):
            req = reply["passport_request"]
            assert req["interval_s"] == 1800 and req["tool"] == "room_executor_report"
            assert all(s in req["text"] for s in ("Acer", "Asus", "email", "подписки", "principal", "не угадывайте"))
            assert "provider_account=null" in req["fields"]["provider_account.label"]
            assert "7d" in req["fields"]["limits"] and "week" in req["fields"]["limits"]
            assert "percent_used" in req["fields"]["limits"] and "percent_used" not in req["text"]
        handle = first["instance"]
        assert not await poll.request_due("dot", handle)
        now += timedelta(seconds=1799)
        assert not await poll.request_due("dot", handle)
        assert not await poll.queue_due()
        now += timedelta(seconds=1)
        assert await poll.queue_due() == 2
        assert not await poll.queue_due()
        result = await room_inbox_wait.room_inbox_wait(ctx(), instance=handle, timeout_s=1)
        assert not result["timed_out"] and not result["messages"] and result["passport_request"]
        assert "passport_request" not in await room_tools.room_inbox(ctx(), instance=handle)
        assert await poll.request_due("dot", second["instance"])
        resumed = await room_instance_tools.room_instance_hello(ctx(), resume=handle)
        assert resumed["passport_request"] and resumed["epoch"] == 2
        with pytest.raises(StaleInstance):
            await poll.request_due("dot", handle)
        with pytest.raises(StaleInstance):
            await poll.request_due("other", resumed["instance"])
    for role, actor in [(HUMAN, "personal"), (SERVICE, "watcher"), (AGENT, "owner")]:
        with writing_as(role):
            assert not await poll.request_due(actor, handle)
            with pytest.raises(ValueError, match="executor token"):
                await room_passport.room_executor_report(ctx(actor), handle)
    async with sqlite_db() as db:
        assert await db.scalar(select(func.count()).select_from(RoomMessageRow)) == 0


async def test_room_report_is_not_admission(sqlite_db):
    with writing_as(AGENT):
        issued = await room_instance_tools.room_instance_hello(ctx(), label="Acer 1")
        handle = issued["instance"]
        with pytest.raises(ValueError, match="percent_used"):
            await room_passport.room_executor_report(ctx(), handle,
                limits=[LimitWindow(window="day", percent_used=120)])
        with pytest.raises(StaleInstance):
            await room_passport.room_executor_report(ctx("other"), handle)
        await room_passport.room_executor_report(
            ctx(), handle, hardware=Hardware(name="Acer"), model=ModelClaim(declared="Test 2"),
            limits=[LimitWindow(window="5h", percent_used=42)], limits_source="get_usage")
        async with sqlite_db() as db:
            reg = await db.get(OfficeExecutorRow, issued["instance_id"])
            assert reg.account_label is None and reg.hardware["name"] == reg.machine == "Acer"
            assert reg.limits[0]["percent_used"] == 42 and reg.model["declared"] == "Test 2"
            assert reg.status == "enrolling" and not reg.ready_until and not reg.projects_available
            assert await db.scalar(select(func.count()).select_from(OfficeExecutorReportRow)) == 1
        with pytest.raises(HelloRequired):
            await probing.office_wait("dot", handle)
        with pytest.raises(HelloRequired):
            await enrollment.office_state("dot", handle, "busy", None, None)
        screen = await agents_screen()
        row = screen.accounts[0].sessions[0]
        assert row.reported_at and row.model == "Test 2" and row.passport_missing == ["account"]
        resumed = await room_instance_tools.room_instance_hello(ctx(), resume=handle)
        await room_passport.room_executor_report(ctx(), resumed["instance"], hardware=Hardware(name="Asus"))
        async with sqlite_db() as db:
            reg = await db.get(OfficeExecutorRow, issued["instance_id"])
            assert reg.model is None and reg.limits is None and reg.machine == "Asus"
        await enrollment.office_hello("dot", resumed["instance"],
            enrollment.HelloClaim("shell", "Asus", "dot", (), registration_version=3))
        assert (await probing.office_wait("dot", resumed["instance"]))["passport_incomplete"]


async def test_startup_requests_a_private_receipt_in_each_epoch(sqlite_db):
    with writing_as(AGENT):
        issued = await room_instance_tools.room_executor_register(ctx(), model="Test 2", session="startup")
        rules = office_rules.snapshot()
        for epoch in (1, 2):
            instance = issued["instance"]
            ack = await room_instance_tools.room_rules_ack(ctx(), instance, rules["version"], rules["sha256"])
            assert ack["passport_request"]["tool"] == "room_executor_report"
            request = await room_inbox_wait.room_inbox_wait(ctx(), instance=instance, timeout_s=1)
            assert not request["messages"] and request["passport_request"]
            result = await room_passport.room_executor_report(
                ctx(), instance, model=ModelClaim(declared="Test 2", effort="high"),
                hardware=Hardware(name="Asus", os="Windows"),
            )
            receipt = result["passport_receipt"]
            assert receipt["recorded"] and receipt["rules_version"] == rules["version"]
            assert receipt["report_id"] and result["epoch"] == epoch
            assert not await poll.request_due("dot", instance)
            async with sqlite_db() as db:
                report = await db.get(OfficeExecutorReportRow, receipt["report_id"])
                assert report.executor_id == issued["instance_id"]
                assert await db.scalar(select(func.count()).select_from(RoomMessageRow)) == 0
            if epoch == 1:
                issued = await room_instance_tools.room_executor_register(
                    ctx(), model="Test 2", session="startup", resume=instance)


async def test_background_wakes_active_polls_once(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    wake = AsyncMock()
    monkeypatch.setattr(events_loop, "deliver_due", AsyncMock())
    monkeypatch.setattr(events_loop, "_prune", AsyncMock())
    monkeypatch.setattr(events_loop, "queue_due", AsyncMock(return_value=1))
    monkeypatch.setattr(events_loop.room_wake, "bump", wake)
    task = asyncio.create_task(events_loop.run_delivery_loop(poll_s=0.01))
    try:
        async with asyncio.timeout(10):   # на загруженной машине первый проход занимает дольше 40 мс
            while not wake.await_count:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.04)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    wake.assert_awaited_once()

async def test_subscription_poll_is_private_and_busy_projection_keeps_enrollment(sqlite_db):
    assert office_rules.VERSION >= 6
    for word in ("provider_account.label", "principal", "email", "30 минут", "7d"):
        assert word in office_rules.TEXT
    with writing_as(AGENT):
        issued = await room_instance_tools.room_executor_register(ctx(), model="Test 2", session="dev")
        handle = issued["instance"]
        now = utc_naive_now()
        windows = [LimitWindow(window="week", percent_used=55, measured_at=now - timedelta(minutes=10)),
                   LimitWindow(window="7d", percent_used=63, measured_at=now),
                   LimitWindow(window="week_fable", percent_used=5, measured_at=now)]
        identity = AccountClaim(label="private@example.invalid", provider="openai")
        result = await room_passport.room_executor_report(ctx(), handle, provider_account=identity,
            limits=windows, limits_source="get_usage", work=[WorkItem(task_id="first")])
        assert "private@example.invalid" not in repr(result)
        row = (await agents_screen()).accounts[0].sessions[0]
        assert row.status == "busy" and row.cards_in_work == 1
        for task in ("first", "second"):
            await tasks.claim(room="main", task_id=task, agent="dot", instance=handle, lease_seconds=600)
        group, = (await agents_screen()).accounts
        assert group.label == identity.label and group.provider == "openai"
        assert [(w.window, w.percent_used) for w in group.windows] == [("week", 63), ("week_fable", 5)]
        assert group.sessions[0].cards_in_work == 2
        await room_passport.room_executor_report(ctx(), handle, work=[])
        row = (await agents_screen()).accounts[0].sessions[0]
        assert row.status == "busy" and row.cards_in_work == 2
        async with sqlite_db() as db:
            reg = await db.get(OfficeExecutorRow, issued["instance_id"])
            assert reg.status == "enrolling" and not reg.ready_until
            assert reg.account_label == identity.label and reg.principal == "dot"
            assert not await db.scalar(select(RoomMessageRow.id))


async def test_unknown_subscriptions_never_share_windows(sqlite_db):
    for invalid in ("dot", "unknown", "Bearer x", "sk-live-foo@example.invalid"):
        with pytest.raises(ValueError):
            AccountClaim(label=invalid)
    with writing_as(AGENT):
        for i in range(4):
            issued = await room_instance_tools.room_instance_hello(ctx(), session=f"dev{i}")
            account = AccountClaim(label="same@example.invalid") if i < 2 else None
            await room_passport.room_executor_report(ctx(), issued["instance"], provider_account=account,
                limits=[LimitWindow(window="7d", percent_used=i)], limits_source="get_usage")
    groups = (await agents_screen()).accounts
    assert len({group.key for group in groups}) == len(groups) == 4
    assert all(group.label != "dot" and len(group.sessions) == 1 for group in groups)
    assert sorted(group.windows[0].percent_used for group in groups) == [0, 1, 2, 3]


async def test_request_and_tool_description_match_the_runtime_settings_schema():
    for text in (poll.FIELDS["runtime_settings"], room_passport.room_executor_report.__doc__):
        for name, field in passport.RuntimeSettings.model_fields.items():
            assert name in text
            assert all(value in text for value in get_args(field.annotation))


async def test_stale_epoch_cannot_overwrite_current_runtime_settings(sqlite_db):
    current = passport.RuntimeSettings(client="claude-code", prompt="local", tools="local")
    outdated = passport.RuntimeSettings(client="codex-cli", prompt="unavailable")

    async def stored():
        async with sqlite_db() as db:
            return list(await db.scalars(select(OfficeExecutorReportRow.body).order_by(OfficeExecutorReportRow.id)))

    with writing_as(AGENT):
        old = await room_instance_tools.room_instance_hello(ctx(), session="one")
        await room_passport.room_executor_report(ctx(), old["instance"], runtime_settings=outdated)
        new = await room_instance_tools.room_instance_hello(ctx(), resume=old["instance"])
        assert new["instance_id"] == old["instance_id"] and new["epoch"] == 2
        await room_passport.room_executor_report(ctx(), new["instance"], runtime_settings=current)
        before = await stored()
        assert before[-1]["runtime_settings"] == {"epoch": 2, "declaration": current.model_dump()}

        # The tool checks the handle first. The locked write must refuse it on its own too.
        with pytest.raises(StaleInstance):
            await room_passport.room_executor_report(ctx(), old["instance"], runtime_settings=outdated)
        for principal, handle in (("dot", old["instance"]), ("other", new["instance"])):
            with pytest.raises(StaleInstance):
                await passport.office_report(principal, handle, passport.UsageReport(runtime_settings=outdated),
                                             room_only=True)
        assert await stored() == before
        [session] = [s for group in (await agents_screen()).accounts for s in group.sessions]
        assert session.runtime_settings == current
