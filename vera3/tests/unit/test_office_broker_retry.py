"""Повтор офера исполнителю брокера: занятый проект пропускается, временный отказ
возвращает карточку с растущей паузой, постоянный — нет, на пределе видна причина.
Время сдвигается в базе, синтетический брокер на SQLite."""
from __future__ import annotations

import asyncio
import contextlib
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_e4_synthetic import open_task, ready_executor, router  # noqa: E402
from test_office_broker_executor import (  # noqa: E402, F401
    PRINCIPAL,
    FakeBroker,
    _offered,
    _ready,
    _row,
    env,
)
from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow  # noqa: E402
from vera_shared.db.models_office_offers import OfficeOfferRow  # noqa: E402
from vera_shared.db.models_office_registry import (  # noqa: E402
    OfficeExecutorEventRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room import (  # noqa: E402
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskRow,
)
from vera_shared.office.dispatch import live, retry, retry_repo  # noqa: E402
from vera_shared.office.dispatch.give_up_summary import summarise_give_ups  # noqa: E402
from vera_shared.office.dispatch.waits_repo import QUOTA_PAUSE  # noqa: E402
from vera_shared.office.executors.broker_repo import (  # noqa: E402
    offered_task,
    open_submission,
)
from vera_shared.office.full_brief import ACTION, HEAD, WRITER, card_step  # noqa: E402
from vera_shared.room.task_events import record_event  # noqa: E402
from vera_shared.timeutil import utc_naive_now  # noqa: E402

pytestmark = pytest.mark.asyncio
KEY = ("main", "t1")
WINDOW = timedelta(seconds=20)
NOTHING: frozenset[str] = frozenset()


async def _age(db, by: timedelta) -> None:
    async with db() as s:
        (await s.get(RoomTaskRow, KEY)).created_at -= by
        if (row := await s.get(OfficeTaskDispatchRow, KEY)) is not None:
            row.updated_at -= by
        for event in await s.scalars(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == "t1")):
            event.at -= by
        await s.commit()


async def _offers(db) -> list[OfficeOfferRow]:
    async with db() as s:
        return list(await s.scalars(select(OfficeOfferRow).where(
            OfficeOfferRow.task_id == "t1").order_by(OfficeOfferRow.offer_epoch,
                                                     OfficeOfferRow.round)))


async def _events(db, kind: str, **data: object) -> list[dict]:
    async with db() as s:
        rows = await s.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.task_id == "t1", RoomTaskEventRow.kind == kind))
        return [d for d in rows if all((d or {}).get(k) == v for k, v in data.items())]


async def _gave_up(db) -> list[RoomMessageRow]:
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow).where(
            RoomMessageRow.message_id.startswith("broker-giveup:"))))


async def _claim(ex, broker: FakeBroker, projects: frozenset[str]) -> None:
    broker.projects = projects
    ex._claim_at = 0.0
    await ex.tick()


async def _due(db, attempt: int = 0) -> None:
    await _age(db, WINDOW + retry.RETRY_DELAYS[attempt] + timedelta(seconds=5))


async def test_claim_follows_the_broker_and_survives_its_silence(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)

    async def claimed() -> list[str]:
        return (await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)).projects_available

    await _claim(ex, broker, NOTHING)
    assert await claimed() == []
    await _claim(ex, broker, frozenset({"office", "sim"}))
    assert await claimed() == ["office"]
    broker.down = True
    await _claim(ex, broker, NOTHING)
    assert await claimed() == ["office"]


async def test_quota_pause_leaves_the_claim_empty_until_the_named_reset(
        sqlite_db, env) -> None:  # noqa: F811
    from datetime import UTC, datetime

    from vera_shared.office.executors.broker_decline import QUOTA_RETRY, quota_until

    now = datetime.now(UTC)
    for named in (timedelta(hours=1), timedelta(days=6)):  # недельный лимит не режется
        assert quota_until((now + named).isoformat(), now) == now + named
    for unknown in (None, "soon", "2099-01-01T00:00:00", "2026-01-01T00:00:00"):
        assert quota_until(unknown, now) == now + QUOTA_RETRY
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.waiting_quota", not_before="2099-01-01T00:00:00", attempt=1)
    await ex.tick()
    row = await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)
    assert row.projects_available == []
    assert await live.offer_due(router(), "main", "t1") == 0
    await _due(sqlite_db)
    assert await retry.retry_pass(router()) == 0  # пауза повторов не тратит
    ex._quota_until, ex._claim_at = None, 0.0
    await ex.tick()
    assert await retry.retry_pass(router()) == 1


async def test_busy_project_is_skipped_and_offered_once_it_is_free(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _claim(ex, broker, NOTHING)
    await open_task(sqlite_db, "t1")
    for _ in range(2):
        assert await live.offer_due(router(), "main", "t1") == 0
    assert await _offers(sqlite_db) == []
    assert len(await _events(sqlite_db, "offer_declined", reason="project_busy")) == 1
    await _due(sqlite_db)
    assert await retry.retry_pass(router()) == 0  # занятый проект повтор не тратит
    await _claim(ex, broker, frozenset({"office"}))
    assert await retry.retry_pass(router()) == 1
    assert len(await _events(sqlite_db, "offer_sent", retry=1)) == 1
    await ex.tick()
    assert len(broker.submitted) == 1
    assert await retry.retry_pass(router()) == 0


async def test_other_executor_gets_the_card_of_a_busy_broker(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from vera_shared.office.routing.grants_service import set_project_grants

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,claude:primary")
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await set_project_grants(room="main", project="Office", principals=[PRINCIPAL, "claude"],
                             changed_by="test", reason="тест")
    other = await ready_executor()
    await _claim(ex, broker, NOTHING)
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    (offer,) = await _offers(sqlite_db)
    assert offer.executor_id == other.split("~")[0]


@pytest.mark.parametrize("code", ["busy", "quota", "disabled"])
async def test_temporary_return_comes_back_after_the_delay(sqlite_db, env, code) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.refuse_submit = code
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    assert await live.offer_due(router(), "main", "t1") == 0
    assert await retry.retry_pass(router()) == 0
    broker.refuse_submit = None
    await _due(sqlite_db)
    assert await retry.retry_pass(router()) == 1
    assert await retry.retry_pass(router()) == 0
    await ex.tick()
    task = await _row(sqlite_db, RoomTaskRow, KEY)
    assert (task.lease_holder, task.fencing_token, len(broker.submitted)) == (PRINCIPAL, 2, 1)
    assert [(o.state, o.reason) for o in await _offers(sqlite_db)] == [
        ("accepted", f"returned_{code}"), ("accepted", None)]


@pytest.mark.parametrize("pickup", [False, True])
async def test_the_next_run_after_a_return_gets_the_whole_brief(sqlite_db, env, monkeypatch, pickup) -> None:  # noqa: F811
    brief = "Цель: " + "я" * 3000 + " Проверка в проде: открыть экран"
    broker = FakeBroker()
    broker.refuse_submit = "busy"
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, KEY)).next_action = card_step(brief)
        await record_event(s, room="main", task_id="t1", kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=brief, data={"action": ACTION})
        await s.commit()
    assert await live.offer_due(router(), "main", "t1") == 1
    # Full-brief recovery is independent of the short offer window on a loaded test host.
    async with sqlite_db() as session:
        await session.execute(update(OfficeOfferRow).values(
            expires_at=utc_naive_now() + timedelta(minutes=5)))
    await ex.tick()
    assert "broker refused" in (await _row(sqlite_db, RoomTaskRow, KEY)).note  # the return has replaced the note
    assert await live.offer_due(router(), "main", "t1") == 0
    broker.refuse_submit = None
    await _due(sqlite_db)
    if pickup:  # the executor takes the card itself, without an offer
        monkeypatch.setenv("OFFICE_SELF_PICKUP", "Office")
        ex._pick_at = 0.0
    else:
        assert await retry.retry_pass(router()) == 1
    await ex.tick()
    (request,) = broker.submitted
    assert request.prompt.count(brief) == 1 and HEAD not in request.prompt
    async with sqlite_db() as s:  # the text is the same, so the run does not look like one of an edited card
        offer = (await _offers(sqlite_db))[-1]
        task = await offered_task(s, ex.holder.instance_id, offer.offer_id)
        assert task.next_action == brief and not (await open_submission(s, task)).changed


@pytest.mark.parametrize(("code", "status"), [
    ("no_repo", "open"),
    ("unavailable", "in_progress"),  # прогон мог начаться: карточка ждёт сверки
])
async def test_permanent_or_unclear_return_is_never_repeated(
        sqlite_db, env, code, status) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.refuse_submit = code
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.refuse_submit = None
    assert await live.offer_due(router(), "main", "t1") == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    task = await _row(sqlite_db, RoomTaskRow, KEY)
    assert (task.status, len(await _offers(sqlite_db)), broker.submitted) == (status, 1, [])


async def test_failed_run_is_not_repeated_by_the_same_instance(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.failed", error_class="adapter_error", message="boom")
    await ex.pump()
    assert await live.offer_due(router(), "main", "t1") == 0
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert len(broker.submitted) == 1


async def test_quota_run_is_cancelled_before_the_next_one(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.waiting_quota", not_before="2026-12-13T10:00:00", attempt=1)
    await ex.pump()
    assert broker.cancelled == [101]
    assert await live.offer_due(router(), "main", "t1") == 0
    await _due(sqlite_db)
    ex._quota_until = None
    await ex.tick()  # слот снова свободен: заявка обновилась
    assert await retry.retry_pass(router()) == 1
    await ex.tick()
    first, second = broker.submitted
    assert first.idempotency_key != second.idempotency_key and list(ex.runs) == [KEY]


async def test_declines_are_repeated_with_growing_delay_up_to_the_limit(
        sqlite_db, env) -> None:  # noqa: F811
    from vera_shared.room.owner_task_actions import continue_by_owner

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.capacity_refusal = "disabled"
    await _offered(sqlite_db, ex)
    assert list(retry.RETRY_DELAYS) == sorted(retry.RETRY_DELAYS)
    for delay in retry.RETRY_DELAYS:
        await ex._hello(frozenset({"office"}))  # the executor announces readiness again
        await _age(sqlite_db, delay + timedelta(seconds=5))
        assert await retry.retry_pass(router()) == 0
        await _age(sqlite_db, WINDOW)
        assert await retry.retry_pass(router()) == 1
        await ex.tick()
        assert await live.offer_due(router(), "main", "t1") == 0
    limit = len(retry.RETRY_DELAYS)
    assert len(await _offers(sqlite_db)) == limit + 1
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, KEY)).note = "прежняя заметка " * 400
        await s.commit()
    for _ in range(2):
        await _age(sqlite_db, timedelta(hours=2))
        assert await retry.retry_pass(router()) == 0
    task = await _row(sqlite_db, RoomTaskRow, KEY)
    assert task.status == "open" and task.note.count("Автоподбор") == 1
    assert f"повторных предложений: {limit}" in task.note
    assert task.note.endswith("прежняя заметка " * 400)  # заметка владельца не обрезается
    assert len(await _events(sqlite_db, "watchdog_action", action=retry_repo.EXHAUSTED)) == 1
    assert broker.submitted == []
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, KEY)).status = "blocked"
        await s.commit()
    await continue_by_owner(room="main", task_id="t1", reason="Попробовать ещё раз")
    broker.capacity_refusal = None
    await ex._hello(frozenset({"office"}))
    assert await retry.retry_pass(router()) == 1  # возврат человеком начинает счёт заново
    await ex.tick()
    assert len(broker.submitted) == 1


async def test_busy_slot_grows_the_pause_but_spends_no_attempts(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.free = 0
    await _offered(sqlite_db, ex)
    for tries in range(4):
        await _due(sqlite_db, tries)
        assert await retry.retry_pass(router()) == 0  # заявка пуста: карточка просто ждёт
        await ex._hello(frozenset({"office"}))  # слот успели занять после заявки
        assert await retry.retry_pass(router()) == 1
        await ex.tick()
    async with sqlite_db() as s:
        past = await retry_repo.history(s, "main", "t1")
    assert (past.attempts, past.tries) == (0, 4)


async def test_queue_behind_a_run_of_another_project_waits_and_goes_on(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office,Sim")
    broker = FakeBroker(projects=frozenset({"office", "sim"}))
    ex = await _ready(sqlite_db, broker)
    broker.free, broker.projects = 0, frozenset({"office"})  # единственный слот занял sim
    ex._claim_at = 0.0
    await ex.tick()
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 0
    for _ in range(20):
        await _age(sqlite_db, timedelta(hours=1))
        assert await retry.retry_pass(router()) == 0
    assert await _offers(sqlite_db) == []
    broker.free = 1
    ex._claim_at = 0.0
    await ex.tick()
    assert await retry.retry_pass(router()) == 1
    await ex.tick()
    assert len(broker.submitted) == 1


async def test_started_run_resets_the_count(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.capacity_refusal = "quota"
    await _offered(sqlite_db, ex)
    broker.capacity_refusal = None
    await _due(sqlite_db)
    assert await retry.retry_pass(router()) == 1
    async with sqlite_db() as s:
        assert (await retry_repo.history(s, "main", "t1")).attempts == 1
    await ex.tick()
    async with sqlite_db() as s:
        assert (await retry_repo.history(s, "main", "t1")).attempts == 0


async def test_many_waiting_cards_are_all_reached(monkeypatch) -> None:
    waiting = [f"many-{n}" for n in range(retry.RETRY_BATCH * 2 + 5)]
    seen: list[str] = []

    async def candidates(*_, **__) -> list[str]:
        return waiting

    async def present(_) -> bool:
        return True

    async def due(_router, _room, task_id: str) -> int:
        seen.append(task_id)
        return 0

    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setattr(retry, "_seen", {})
    monkeypatch.setattr(retry, "get_session", contextlib.asynccontextmanager(_no_session))
    monkeypatch.setattr(retry_repo, "has_broker_executors", present)
    monkeypatch.setattr(retry_repo, "candidates", candidates)
    monkeypatch.setattr(retry, "retry_due", due)
    sizes = []
    for _ in range(3):
        before = len(seen)
        await retry.retry_pass(router())
        sizes.append(len(seen) - before)
    assert sizes == [retry.RETRY_BATCH, retry.RETRY_BATCH, 5] and seen == waiting
    monkeypatch.setattr(retry, "RETRY_BUDGET_S", 0)  # срок вышел — одна карточка за проход
    for expected in waiting[:3]:
        await retry.retry_pass(router())
        assert seen[-1] == expected


async def _no_session():
    yield None


async def test_queue_is_not_read_without_broker_executors(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    async def unexpected(*_, **__):
        raise AssertionError("queue must not be read")

    await ready_executor()  # обычный исполнитель v2
    with monkeypatch.context() as patched:
        patched.setattr(retry_repo, "candidates", unexpected)
        assert await retry.retry_pass(router()) == 0


async def test_expired_or_paused_broker_is_not_free(sqlite_db, env) -> None:  # noqa: F811
    from vera_shared.timeutil import utc_naive_now

    ex = await _ready(sqlite_db, FakeBroker())
    now = utc_naive_now()
    async with sqlite_db() as s:
        row = await s.get(OfficeExecutorRow, ex.holder.instance_id)
        until = row.ready_until
        assert await retry_repo.has_free_broker(s, "Office", now)
        assert not await retry_repo.has_free_broker(s, "Office", until)
        row.paused_until = now + timedelta(minutes=1)
        await s.flush()
        assert not await retry_repo.has_free_broker(s, "Office", now)


@pytest.mark.parametrize("enabled", [True, False])
async def test_long_wait_for_a_busy_project_ends_with_a_reason(
        sqlite_db, env, monkeypatch, enabled) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _claim(ex, broker, NOTHING)
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 0
    if not enabled:
        monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "")
    await _age(sqlite_db, retry.WAIT_LIMIT + timedelta(minutes=1))
    assert await retry.retry_pass(router()) == 0
    task = await _row(sqlite_db, RoomTaskRow, KEY)
    assert "свободного исполнителя брокера нет уже 24 ч" in task.note
    assert await _gave_up(sqlite_db) == []  # сводка уходит, когда день кончился
    await _claim(ex, broker, frozenset({"office"}))
    await _age(sqlite_db, timedelta(days=1))
    for _ in range(2):
        assert await retry.retry_pass(router()) == 0
    summary = await _gave_up(sqlite_db)
    assert len(summary) == int(enabled)
    assert all((m.to_agent, m.status, m.task_id) == ("dot", "info", None) and "«t1»" in m.body
               for m in summary)


async def test_one_summary_names_all_the_cards_still_waiting(sqlite_db, env) -> None:  # noqa: F811
    from vera_shared.room.task_events import record_event
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    for task_id in ("t1", "t2", "t3"):
        await open_task(sqlite_db, task_id)
        async with sqlite_db() as s:
            await record_event(s, room="main", task_id=task_id, kind="watchdog_action",
                               data={"action": retry_repo.EXHAUSTED})
            await s.flush()
            for event in await s.scalars(select(RoomTaskEventRow).where(
                    RoomTaskEventRow.task_id == task_id)):
                event.at = now - timedelta(days=1)
            if task_id == "t3":  # её уже взяли вручную и закрыли
                (await s.get(RoomTaskRow, ("main", task_id))).status = "done"
            await s.commit()
    for _ in range(2):
        await summarise_give_ups("main", now)
    (summary,) = await _gave_up(sqlite_db)
    assert "карточек — 2: «t1», «t2»." in summary.body


async def test_named_quota_pause_is_not_counted_as_waiting(sqlite_db, env) -> None:  # noqa: F811
    from datetime import UTC, datetime

    async def pass_time(by: timedelta) -> None:
        await _age(sqlite_db, by)
        async with sqlite_db() as s:
            for event in await s.scalars(select(OfficeExecutorEventRow).where(
                    OfficeExecutorEventRow.kind == QUOTA_PAUSE)):
                until = datetime.fromisoformat(event.data["until"]) - by
                event.at, event.data = event.at - by, {"until": until.isoformat()}
            await s.commit()

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    reset = datetime.now(UTC) + timedelta(days=3)
    broker.emit(101, "run.waiting_quota", not_before=reset.isoformat(), attempt=1)
    await ex.tick()
    async with sqlite_db() as s:
        (alert,) = await s.scalars(select(RoomMessageRow).where(
            RoomMessageRow.message_id.startswith("broker-alert:")))
    assert "лимит подписки исчерпан" in alert.body
    assert await live.offer_due(router(), "main", "t1") == 0
    await pass_time(timedelta(days=3, hours=23))
    assert await retry.retry_pass(router()) == 0
    assert retry_repo.GAVE_UP not in (await _row(sqlite_db, RoomTaskRow, KEY)).note
    await pass_time(timedelta(hours=2))
    assert await retry.retry_pass(router()) == 0
    card = await _row(sqlite_db, RoomTaskRow, KEY)
    assert card.status == "open" and retry_repo.GAVE_UP not in card.note
    ex._quota_until = None
    ex._claim_at = 0.0
    await ex.tick()
    assert await retry.retry_pass(router()) == 1


async def test_overlapping_pauses_are_subtracted_once() -> None:
    from datetime import datetime

    start, hour = datetime(2026, 12, 1), timedelta(hours=1)
    plan = retry.RetryPlan(1, start, 0, 0, frozenset(), (
        (start - hour, start + 2 * hour), (start + hour, start + 4 * hour),
        (start + 2 * hour, start + 3 * hour), (start + 9 * hour, start + 90 * hour)))
    assert plan.waited(start + 10 * hour) == 5 * hour


async def test_a_held_card_waits_without_using_up_attempts(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.capacity_refusal = "quota"
    await _offered(sqlite_db, ex)
    await _due(sqlite_db)
    for held, sent in ((True, 0), (False, 1)):
        async with sqlite_db() as s:
            (await s.get(RoomTaskRow, KEY)).recovery_hold = held
            await s.commit()
        assert await retry.retry_due(router(), "main", "t1") == sent


async def test_ordinary_executor_is_not_offered_again(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import set_policy
    from vera_shared.office.dispatch.accept import office_decline

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    handle = await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "t1")
    assert await live.offer_due(router(), "main", "t1") == 1
    (offer,) = await _offers(sqlite_db)
    await office_decline("claude", handle, offer.offer_id, offer.offer_epoch, "busy")
    await _age(sqlite_db, timedelta(hours=30))
    assert await retry.retry_pass(router()) == 0
    assert len(await _offers(sqlite_db)) == 1
    assert (await _row(sqlite_db, RoomTaskRow, KEY)).note is None


async def test_live_and_retry_do_not_wait_for_shadow(monkeypatch) -> None:
    seen: list[str] = []
    shadow_started = asyncio.Event()
    shadow_stopped = asyncio.Event()

    async def shadow(_router) -> int:
        shadow_started.set()
        try:
            await asyncio.Future()
        finally:
            shadow_stopped.set()
        return 0

    async def live_once(_router) -> int:
        await shadow_started.wait()
        seen.append("live")
        if len(seen) == 1:
            raise RuntimeError("a failed live pass must not skip retry")
        raise asyncio.CancelledError

    async def retry_once(_router) -> int:
        seen.append("retry")
        return 0

    monkeypatch.setattr(live, "PASS_INTERVAL_S", 0)
    monkeypatch.setattr(live, "shadow_pass", shadow)
    monkeypatch.setattr(live, "live_pass", live_once)
    monkeypatch.setattr(live, "retry_pass", retry_once)
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(2):
            await live.run_forever(router())
    assert seen == ["live", "retry", "live"]
    assert shadow_stopped.is_set()


async def test_live_does_not_route_until_dependency_is_done(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import set_policy

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    await ready_executor()
    await set_policy(sqlite_db, ["claude"])
    await open_task(sqlite_db, "prerequisite")
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, KEY)).depends_on = ["prerequisite"]
        await s.commit()

    calls: list[str] = []
    decide = live.decide_bounded

    async def record_decision(router, context, now):
        calls.append(context.task_id)
        return await decide(router, context, now)

    monkeypatch.setattr(live, "decide_bounded", record_decision)
    assert await live.offer_due(router(), "main", "t1") == 0
    assert calls == []

    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "prerequisite"))).status = "done"
        await s.commit()
    assert await live.offer_due(router(), "main", "t1") == 1
    assert calls == ["t1"]
