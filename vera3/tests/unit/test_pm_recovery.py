"""Deadline recovery shares the original task, ownership gate and dispatch fence."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_release_wait
from dashboard import pm_supervision as pm
from dashboard.watchdog_blocked import dispatch_blocked
from office_pm_helpers import coordinator_on
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatcher_names import DISPATCHER
from vera_shared.office.janitor import service as janitor
from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.office.janitor.rules import PROPOSE_CLOSE, decide
from vera_shared.office.pm_recovery import recover
from vera_shared.room import (
    queue_checks,
    task_progress,
    task_queue,
    task_wait,
    tasks,
    watchdog,
)
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MIN = timedelta(minutes=1)


async def claim(key, seconds=600):
    await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=seconds)


async def get(key):
    async with get_session() as db:
        return await db.get(RoomTaskRow, ("main", key))


async def test_pr_wait_stays_out_of_pickup_even_after_deploy(sqlite_db, monkeypatch):
    await claim("release")
    await task_wait.wait(room="main", task_id="release", agent="claude", fencing_token=1,
                         until_seconds=180, reason=f"Ждём завершение полного CI #1080 exact {'a' * 40}")
    await tasks.release(room="main", task_id="release", agent="claude", fencing_token=1, status="open")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "release"))
        row.project, row.auto_pickup = "muai", True
        row.last_progress_text = f"Реализация опубликована в #1080, exact {'a' * 40}."
    now = utc_naive_now() + 10 * MIN
    ref = PrRef("zapleoceo/muai", 1080)
    wait_until = (await get("release")).waiting_until
    monkeypatch.setattr(pm_release_wait, "_checked_at", None)
    for status, text in [
        (None, "Ждём завершение"),
        (PrStatus(False, False, state="open"), "открыт, ждёт ревью"),
        (PrStatus(True, False, "b" * 40), "влит, ждёт подтверждённой выкладки"),
        (PrStatus(True, True, "b" * 40, "https://github.com/zapleoceo/muai/actions/runs/12"),
         "выкладка подтверждена, ждёт приёмки"),
    ]:
        pr_statuses = AsyncMock(return_value={ref: status})
        monkeypatch.setattr(pm_release_wait, "pr_statuses", pr_statuses)
        now += 6 * MIN
        await pm_release_wait.refresh_release_waits("main", now)
        pr_statuses.assert_awaited_once_with([ref], calls=4)
        async with get_session() as db:
            row = await db.get(RoomTaskRow, ("main", "release"))
            label = (await attention_map(db, [row], now))["main", "release"]
            assert text in label.label_ru
            assert label.label_ru.startswith("Ждём завершение полного CI #1080")
            assert row.waiting_until == wait_until and row.status == "open"
            assert row.waiting_decision_owner is None
            assert not await recover(db, row, label, now)
            assert not await queue_checks._still_eligible(db, row, now, "dot")

    monkeypatch.setattr(janitor, "pr_statuses", pr_statuses)
    after_quiet = now + timedelta(hours=2)
    planned = await janitor._plan(after_quiet)
    facts = next(facts for row, facts in planned if row.task_id == "release")
    assert decide(facts, after_quiet).kind == PROPOSE_CLOSE

    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "release"))
        row.waiting_reason = f"Ждём завершение полного CI #1079 exact {'a' * 40}, затем начать разработку"
        assert await queue_checks._still_eligible(db, row, now, "dot")
        row.waiting_reason = f"Ждём CI #1080 exact {'a' * 40}"
        row.last_progress_text = f"Реализация опубликована в #1080.\nСоседний PR #1079 exact {'a' * 40}"
        assert await queue_checks._still_eligible(db, row, now, "dot")
        row.project = "Veranda"
        row.waiting_reason = "Выпуск PR https://github.com/zapleoceo/veranda_my/pull/120"
        assert not await queue_checks._still_eligible(db, row, now, "dot")
        row.project = "muai"
        row.waiting_reason = "Выпуск PR https://github.com/zapleoceo/muai/pull/1080"
    closed = AsyncMock(return_value={ref: PrStatus(False, False, state="closed")})
    monkeypatch.setattr(pm_release_wait, "pr_statuses", closed)
    await pm_release_wait.refresh_release_waits("main", after_quiet)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "release"))
        assert "закрыт без слияния" in row.waiting_reason
        label = (await attention_map(db, [row], after_quiet))["main", "release"]
        assert await recover(db, row, label, after_quiet)


async def test_requeue_timed_wait_once_without_forcing_automatic_pickup(sqlite_db, monkeypatch):
    await claim("pending")
    await task_wait.wait(room="main", task_id="pending", agent="claude", fencing_token=1,
                         until_seconds=180, reason="check build", decision_owner="ci")
    start = utc_naive_now()
    assert not await pm.reconcile_office(start + MIN)
    live = await get("pending")
    assert live.lease_holder == "claude"
    late = start + 11 * MIN
    record = pm.record_event

    async def fail(*args, **kwargs):
        raise RuntimeError("no journal")

    monkeypatch.setattr(pm, "record_event", fail)
    assert not await pm.reconcile_office(late)
    assert (await get("pending")).waiting_until
    monkeypatch.setattr(pm, "record_event", record)
    assert await pm.reconcile_office(late) == ["pending"]
    assert not await pm.reconcile_office(late)
    row = await get("pending")
    assert row.status == "open" and row.lease_holder is None and not row.auto_pickup
    assert row.waiting_until is None and row.waiting_decision_owner is None
    assert row.fencing_token == 1 and not row.pending_handoff_to
    async with get_session() as db:
        actions = list(await db.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.kind == "watchdog_action")))
    assert [d["action"] for d in actions] == ["pm_requeue", "pm_followup"]


async def test_blocked_requeues_unless_a_dependency_is_missing(sqlite_db):
    await claim("dep")
    await tasks.release(room="main", task_id="dep", agent="claude", fencing_token=1, status="done")
    for key, reason in (("ok", "depends_on=dep"), ("unknown", "need access"), ("missing", "depends_on=absent")):
        await claim(key)
        await task_progress.set_state(room="main", task_id=key, agent="claude", fencing_token=1,
                                      state="blocked", reason=reason)
        async with get_session() as db:
            row = await db.get(RoomTaskRow, ("main", key))
            row.depends_on = ["absent" if key == "missing" else "dep"]
            row.auto_pickup = True
    now = utc_naive_now()
    assert not await pm.reconcile_office(now + MIN)
    assert set(await pm.reconcile_office(now + 11 * MIN)) == {"ok", "unknown", "missing"}
    assert (await get("ok")).status == "open" and (await get("ok")).auto_pickup
    assert (await get("unknown")).status == "open"
    assert (await get("missing")).status == "blocked"
    assert not await dispatch_blocked(now + 12 * MIN)


@pytest.mark.parametrize("stage", ["review", "qa_submitted", "qa_running", "qa_fallback",
                                   "qa_passed", "qa_rejected", "qa_deployed"])
async def test_review_followup_then_dispatch_no_reissue(sqlite_db, stage):
    await claim("work", 3600)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.priority = 0
        await record_event(db, room="main", task_id="work", kind=stage, fencing_token=1,
                           agent="claude", data={"sha": "a"*40})
    start = utc_naive_now() + (5 if stage == "qa_fallback" else 0) * MIN
    assert not await pm.reconcile_office(start + MIN)
    if stage in ("review", "qa_deployed"):
        assert await pm.reconcile_office(start + 16 * MIN) == ["work"]
    else:
        assert not await pm.reconcile_office(start + 16 * MIN)
    assert not await pm.reconcile_office(start + 17 * MIN)
    await coordinator_on(sqlite_db, start + 32 * MIN, DISPATCHER)
    assert not await pm.reconcile_office(start + 32 * MIN)
    async with get_session() as db:
        notices = list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))
        if stage in ("review", "qa_deployed"):
            assert [n.to_agent for n in notices] == ["claude"]
            assert "a"*40 not in notices[0].body
        else:
            assert not notices
    actions = (await watchdog.run_once(start + 180 * MIN))["actions"]
    row = await get("work")
    if stage != "review":  # a code review is advice, so a lost executor frees the card as usual
        assert ("main", "work", "lease_expired") in actions
        async with get_session() as db:
            row.status, row.auto_pickup, row.lease_holder = "open", True, None
            assert await queue_checks._still_eligible(db, row, start + 180 * MIN, "dot")
        return
    assert not actions
    assert row.status == "in_progress" and row.lease_holder == "claude" and row.fencing_token == 1
    async with get_session() as db:
        row.status, row.auto_pickup, row.lease_holder = "open", True, None
        assert not await queue_checks._still_eligible(db, row, start + 180 * MIN, "dot")


async def test_owner_deferral_survives_every_loop_and_expired_handoff(sqlite_db):
    await claim("later")
    await snooze_by_owner(room="main", task_id="later", reason="private", span=timedelta(hours=5))
    await claim("handoff")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "handoff"))
        row.pending_handoff_to = "dot"
    now = utc_naive_now() + 55 * MIN
    assert await pm.reconcile_office(now) == ["handoff"]
    row = await get("handoff")
    assert row.status == "open" and not row.pending_handoff_to
    assert not await watchdog.check_task("main", "later", now)
    assert (await get("later")).lease_holder == "claude"


async def test_review_not_counted_against_pickup_batch_limit(sqlite_db, monkeypatch):
    monkeypatch.setattr(task_queue, "CANDIDATES", 1)
    for key in ("submitted", "ready"):
        await tasks.open_task(room="main", task_id=key, agent="dot", title=key, paths=None,
                              project="Vera", auto_pickup=True, next_action="implement", responsible="dot",
                              priority=1 if key == "submitted" else 2)
    async with get_session() as db:
        await record_event(db, room="main", task_id="submitted", kind="review", agent="dot")
    selected = await task_queue.next_task(room="main", agent="claude", project="Vera",
                                          lease_seconds=900, session=None, account=None)
    assert selected["task_id"] == "ready"


@pytest.mark.parametrize("stage", ["qa_submitted", "qa_fallback"])
async def test_pm_does_not_remind_about_advice(sqlite_db, stage):
    await claim("advice", 7200)
    async with get_session() as db:
        event = await record_event(db, room="main", task_id="advice", kind=stage,
                                   fencing_token=1, agent="dot", data={"manual": stage == "qa_fallback"})
        row = await db.get(RoomTaskRow, ("main", "advice"))
        row.next_checkpoint_at = event.at + 90 * MIN  # the plan of the card, which a hand-in would override
    assert not await pm.reconcile_office(event.at + 16 * MIN)
