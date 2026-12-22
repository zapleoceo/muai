"""Сбой сервера брокера: карточка возвращается временно, исполнитель или проект встаёт на паузу,
о причине одно сообщение, а не по сообщению на карточку."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_office_broker_retry import (  # noqa: F401
    KEY,
    FakeBroker,
    _due,
    _offered,
    _offers,
    _ready,
    _row,
    env,
    router,
)
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office.dispatch import live, retry
from vera_shared.office.executors.broker_claim import NO_ROOM, NO_ROOM_AFTER, EmptyClaim
from vera_shared.office.executors.broker_faults import (
    FAULT_LIMIT,
    PAUSE_MAX,
    WHOLE,
    FaultPauses,
    card_faults,
    fault_scope,
    note_end,
)
from vera_shared.office.executors.broker_progress import RunOutcome
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder

pytestmark = pytest.mark.asyncio


def _failed(code: str) -> RunOutcome:
    return RunOutcome("failed", f"{code}: m", error_class=code)


async def _alerts(db) -> list[RoomMessageRow]:
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow).where(
            RoomMessageRow.message_id.startswith("broker-alert:"))))


async def _after_the_pause(ex) -> None:
    ex._faults._until.clear()
    ex._claim_at = 0.0
    await ex.tick()


async def test_full_disk_pauses_the_executor_and_returns_the_card(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.failed", error_class="workspace_disk_full", message="12 MB free")
    await ex.tick()
    task = await _row(sqlite_db, RoomTaskRow, KEY)
    assert (task.status, task.lease_holder) == ("open", None)
    assert "workspace_disk_full" in task.note and "it will be offered again" in task.note
    assert [o.reason for o in await _offers(sqlite_db)] == ["returned_host_fault"]
    assert ex._claimed == frozenset()
    (alert,) = await _alerts(sqlite_db)
    assert (alert.to_agent, alert.status, alert.task_id) == ("dot", "request", "t1")
    assert "кончилось место" in alert.body and "код workspace_disk_full" in alert.body
    assert "12 MB" not in alert.body  # текст брокера в комнату не идёт
    assert await live.offer_due(router(), "main", "t1") == 0
    await _due(sqlite_db)
    assert await retry.retry_pass(router()) == 0  # пауза повторов не тратит
    await _after_the_pause(ex)
    assert await retry.retry_pass(router()) == 1
    await ex.tick()
    assert len(broker.submitted) == 2
    broker.emit(102, "run.failed", error_class="workspace_disk_full", message="12 MB free")
    await ex.tick()
    assert len(await _alerts(sqlite_db)) == 1 and ex._faults._streak == {WHOLE: 2}


async def test_offer_during_the_pause_is_declined_as_temporary(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    ex._faults.note(_failed("account_unavailable"), "office", datetime.now(UTC))
    await _offered(sqlite_db, ex)
    assert [(o.state, o.reason) for o in await _offers(sqlite_db)] == [("declined", "disabled")]
    assert broker.submitted == []


async def test_broken_project_leaves_the_other_projects(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office,Sim")
    broker = FakeBroker(projects=frozenset({"office", "sim"}))
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.failed", error_class="workspace_sync_failed", message="m")
    await ex.tick()
    assert ex._claimed == frozenset({"sim"})
    (alert,) = await _alerts(sqlite_db)
    assert "проект office" in alert.body


async def test_disabled_broker_leaves_the_claim_empty(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    for refusal, claimed in (("disabled", frozenset()), (None, frozenset({"office"}))):
        broker.capacity_refusal, ex._claim_at = refusal, 0.0
        await ex.tick()
        assert ex._claimed == claimed


async def test_card_that_keeps_meeting_server_faults_waits_for_a_person(
        sqlite_db, env) -> None:  # noqa: F811
    from vera_shared.room.owner_task_actions import continue_by_owner

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    codes = ("worker_lost", "workspace_disk_full", "model_unavailable")
    assert len(codes) == FAULT_LIMIT
    for number, code in enumerate(codes, start=1):
        broker.emit(100 + number, "run.failed", error_class=code, message="m")
        await ex.tick()
        assert await live.offer_due(router(), "main", "t1") == 0
        await _due(sqlite_db)
        await _after_the_pause(ex)
        assert await retry.retry_pass(router()) == int(number < FAULT_LIMIT)
        await ex.tick()
    assert len(broker.submitted) == FAULT_LIMIT
    task = await _row(sqlite_db, RoomTaskRow, KEY)
    assert (task.status, task.lease_holder) == ("blocked", None)
    assert f"failed {FAULT_LIMIT} times on this card, last model_unavailable" in task.note
    assert [o.reason for o in await _offers(sqlite_db)] == [
        "returned_run_lost", "returned_host_fault", "returned_host_fault"]
    async with sqlite_db() as s:
        (stopped,) = await s.scalars(select(RoomMessageRow).where(
            RoomMessageRow.message_id.startswith("broker-stop:")))
    assert (stopped.task_id, stopped.to_agent) == ("t1", "dot")
    await continue_by_owner(room="main", task_id="t1", reason="Сервер исправлен")
    assert await live.offer_due(router(), "main", "t1") == 1  # счёт начинается заново
    await ex.tick()
    broker.emit(104, "run.failed", error_class="worker_lost", message="m")
    await ex.tick()
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).status == "open"


async def test_repeated_finish_counts_the_same_fault_once(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from vera_shared.office.executors import broker_runs

    async def broken(**_) -> None:
        raise RuntimeError("database")

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.failed", error_class="worker_lost", message="m")
    with monkeypatch.context() as patched:
        patched.setattr(broker_runs.task_lifecycle, "release", broken)
        await ex.pump()
    assert [o.reason for o in await _offers(sqlite_db)] == ["returned_run_lost"]
    run = ex.runs[KEY]
    assert await card_faults(run, run.outcome) == 1


async def test_exhausted_subscription_pauses_until_the_named_reset(
        sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    ex._faults._streak = {WHOLE: 2}
    reset = datetime.now(UTC) + timedelta(days=3)
    broker.emit(101, "run.failed", error_class="quota_exhausted", message="weekly limit",
                reset_at=reset.isoformat())
    await ex.tick()
    assert ex._quota_until == reset and ex._claimed == frozenset()
    assert ex._faults._streak == {WHOLE: 2} and broker.cancelled == []
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).status == "open"
    assert [o.reason for o in await _offers(sqlite_db)] == ["returned_quota"]
    (alert,) = await _alerts(sqlite_db)
    assert "лимит подписки исчерпан" in alert.body and "weekly limit" not in alert.body


async def test_scope_of_the_refused_settings_and_models() -> None:
    for code in ("model_unavailable", "billing_mode_refused"):
        assert fault_scope(_failed(code), "office") == WHOLE
    assert fault_scope(_failed("settings_refused"), "office") == "office"
    assert fault_scope(_failed("quota_exhausted"), "office") is None


async def test_each_cause_and_each_executor_gets_its_own_message(
        sqlite_db, env) -> None:  # noqa: F811
    from office_e4_synthetic import open_task

    await open_task(sqlite_db, "t1")
    first, second = (LeaseHolder(name, "i", "i", 1, "agent:x")
                     for name in ("broker-claude", "broker-codex"))
    pauses = {first: FaultPauses(), second: FaultPauses()}
    for who, code in ((first, "workspace_disk_full"), (first, "workspace_disk_full"),
                      (first, "account_unavailable"), (first, "workspace_sync_failed"),
                      (second, "workspace_disk_full"), (second, "workspace_sync_failed")):
        run = ActiveRun("main", "t1", 1, 101, "office", outcome=_failed(code))
        await note_end(pauses[who], who, run)
    alerts = await _alerts(sqlite_db)
    assert len(alerts) == 5
    assert [a.from_agent for a in alerts].count("broker-codex") == 2


async def test_long_empty_claim_is_reported_once(sqlite_db, env) -> None:  # noqa: F811
    claim, now = EmptyClaim("broker-claude"), datetime(2026, 12, 22, 8, tzinfo=UTC)
    await claim.note("disabled", now)
    await claim.note("disabled", now + timedelta(minutes=14))
    assert await _alerts(sqlite_db) == []
    for minutes in (15, 40, 60):
        await claim.note("disabled", now + timedelta(minutes=minutes))
    (alert,) = await _alerts(sqlite_db)
    assert (alert.to_agent, alert.status, alert.task_id) == ("dot", "info", None)
    assert "профиль исполнителя у брокера выключен" in alert.body
    now += timedelta(hours=1)
    await claim.note(NO_ROOM, now)
    await claim.note(None, now + timedelta(hours=1))  # заявка ожила: счёт с начала
    await claim.note(NO_ROOM, now + timedelta(hours=1))
    await claim.note(NO_ROOM, now + timedelta(hours=1) + NO_ROOM_AFTER / 2)
    assert len(await _alerts(sqlite_db)) == 1
    await claim.note(NO_ROOM, now + timedelta(hours=1) + NO_ROOM_AFTER)
    assert len(await _alerts(sqlite_db)) == 2


@pytest.mark.parametrize("refusal", ["disabled", "not_allowed", None])
async def test_closed_profile_is_told_to_the_owner(sqlite_db, env, refusal) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.capacity_refusal, broker.enabled = refusal, refusal is not None
    for _ in range(3):
        ex._claim_at = 0.0
        await ex.tick()
        ex._empty._since -= timedelta(minutes=20)
    assert ex._claimed == frozenset()
    (alert,) = await _alerts(sqlite_db)
    assert f"claim-{refusal or 'disabled'}" in alert.message_id


async def test_pause_grows_to_its_limit_and_a_good_end_resets_it() -> None:
    pauses, now = FaultPauses(), datetime(2026, 12, 22, tzinfo=UTC)
    for minutes in (5, 10, 20, 40, 60, 60):
        assert pauses.note(_failed("workspace_disk_full"), "office", now) == WHOLE
        assert pauses.until(WHOLE) == now + timedelta(minutes=minutes)
        # соседний прогон кончился во время паузы: она не растёт и не снимается
        assert pauses.note(_failed("worker_lost"), "office", now) is None
        assert pauses.note(RunOutcome("completed", ""), "office", now) is None
        assert pauses.held(now) == {WHOLE}
        now = pauses.until(WHOLE)
        assert pauses.held(now) == frozenset()
    assert pauses.until(WHOLE) - now <= PAUSE_MAX
    pauses.note(RunOutcome("cancelled", ""), "office", now)
    assert pauses._streak == {WHOLE: 6}
    assert pauses.note(_failed("adapter_error"), "office", now) is None  # ошибка карточки
    assert pauses._streak == {}
    assert pauses.note(_failed("workspace_sync_failed"), "office", now) == "office"
    assert pauses.held(now) == {"office"}
