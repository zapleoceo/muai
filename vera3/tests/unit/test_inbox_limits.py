"""Repeats of the inbox end: one last state with a reason and one card for DOT and Duet."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import failed, recovery, stuck_signal
from dashboard.console.studio_team import state as st
from sqlalchemy import literal, select
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import job_lease, jobs, limits
from vera_shared.inbox.clarification import answer_clarification, request_clarification
from vera_shared.inbox.wake import FAILED, MEDIA, wake
from vera_shared.timeutil import utc_naive_now

NOW = utc_naive_now()


def job(kind=jobs.INPUT, **body):
    return Item(kind=kind, id="1", body={"id": "1", "state": "queued", "at": jobs.stamp(NOW), **body})


def drain(item, step):
    """Run `step` at each due time until nothing is scheduled. Returns the pauses in seconds."""
    now, pauses = NOW, []
    while len(pauses) < 200:
        step(item, now)
        if "due" not in item.body:
            break
        due = jobs.datetime.fromisoformat(item.body["due"])
        pauses.append((due - now).total_seconds())
        now = due
    return pauses


def test_undecided_input_repeats_later_each_time_and_then_stops():
    item = job()
    pauses = drain(item, lambda i, now: limits.recheck(i, "fallback", now))
    assert pauses[:6] == [60, 120, 240, 480, 900, 900] and len(pauses) == limits.RECHECKS.tries
    assert timedelta(hours=11) < timedelta(seconds=sum(pauses)) < limits.RECHECKS.span
    assert item.body["state"] == FAILED and item.body["manual_review"]
    assert item.body["failed_why"] == "модель не дала решения"


def test_crashes_of_the_code_stop_sooner_than_an_outage():
    item = job(failures=jobs.QUICK_FAILURES - 1)
    pauses = drain(item, lambda i, now: limits.recheck(
        i, "fallback", now, failures=i.body["failures"] + 1, error="KeyError"))
    assert timedelta(seconds=sum(pauses)) < timedelta(hours=3)
    assert (item.body["state"], item.body["failed_why"]) == (FAILED, "сбой KeyError")


def test_a_day_of_a_stopped_service_is_not_a_day_of_attempts():
    item = job(rechecks=1, retry_since=jobs.stamp(NOW - timedelta(days=2)))
    limits.recheck(item, "fallback", NOW)
    assert item.body["state"] == "fallback"
    item.body = {**item.body, "rechecks": limits.MIN_TRIES}
    limits.recheck(item, "fallback", NOW)
    assert item.body["state"] == FAILED


def test_failed_delivery_stops_and_a_good_pass_starts_a_new_count():
    item = job(jobs.DELIVERY, task="card")
    pauses = drain(item, lambda i, now: limits.fault(i, now, "OSError"))
    assert pauses[:4] == [2, 4, 8, 16] and max(pauses) == 900 and len(pauses) == limits.DELIVERIES.tries
    assert item.body["state"] == FAILED and "manual_review" not in item.body
    item = job(jobs.DELIVERY)
    limits.fault(item, NOW, "OSError")
    jobs.finish(item, "sent", due=NOW)
    assert not {"failures", "error", "retry_since"} & item.body.keys()


def test_media_is_not_awaited_forever():
    item = job()
    limits.wait_media(item, NOW, timedelta(minutes=5))
    assert item.body["state"] == "specialist" and item.body["due"]
    limits.wait_media(item, NOW + limits.MEDIA_SPAN + timedelta(minutes=1), timedelta(minutes=5))
    assert item.body["state"] == FAILED


@pytest.mark.asyncio
async def test_a_delivery_that_kills_the_process_is_counted(sqlite_db, monkeypatch):
    monkeypatch.setattr(job_lease, "DUE_NOW", literal("9999"))
    await st.put(jobs.DELIVERY, "1", {"id": "1", "state": "queued", "due": jobs.stamp(NOW)})
    for _ in range(jobs.QUICK_FAILURES):
        assert await jobs.reserve(jobs.DELIVERY)
    assert await jobs.reserve(jobs.DELIVERY) is None
    saved = await st.find(jobs.DELIVERY, "1")
    assert saved["failures"] == jobs.QUICK_FAILURES and "fence" not in saved


async def signalled():
    async with get_session() as db:
        return list(await db.scalars(select(RoomTaskRow).where(
            RoomTaskRow.task_id.startswith("vera-inflow-stuck-"))))


@pytest.mark.asyncio
async def test_spent_attempts_reach_dot_and_duet_in_one_card(sqlite_db, monkeypatch):
    now = utc_naive_now()
    await configure()
    await add(sqlite_db, event(1, received_at=now - timedelta(minutes=20)),
              event(2, received_at=now - timedelta(minutes=20)))
    last = {"state": FAILED, "failed_at": jobs.stamp(now), "failed_why": "модель не дала решения"}
    for ident, decision in (("1", "pending"), ("2", "memory")):
        await st.put(jobs.INPUT, ident, last)
        await st.put(repo.RECEIPT, ident, {"decision": decision})
    await st.put(jobs.DELIVERY, "9", {**last, "task": "some-card", "failed_why": "сбой OSError"})
    assert await stuck_signal.signal(await failed.find_failed(now, stuck_signal.SCAN), now)
    [card] = await signalled()
    assert card.project == "personal" and card.responsible == "Server_Dispatcher"
    for part in ("№1", "карточка some-card", "модель не дала решения", "сбой OSError"):
        assert part in card.next_action
    assert "№2" not in card.next_action and "private" not in card.next_action
    later = now + stuck_signal.GAP * 2
    assert await stuck_signal.signal(await failed.find_failed(later, stuck_signal.SCAN), later) is None
    # Повтор вручную, который снова исчерпан, это новый сбой и новый сигнал.
    await st.put(jobs.INPUT, "1", {**last, "failed_at": jobs.stamp(later)})
    assert await stuck_signal.signal(await failed.find_failed(later, stuck_signal.SCAN), later)


@pytest.mark.asyncio
async def test_a_stalled_recognition_is_signalled_once_until_it_leaves_the_scan(sqlite_db):
    start = utc_naive_now()
    await configure()
    await add(sqlite_db, event(1, received_at=start))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    stalled = [{"id": 1, "stage": "media_stalled", "age_s": 3700}]
    assert await stuck_signal.signal(stalled, start + timedelta(seconds=3700))
    end = start + limits.MEDIA_SPAN + timedelta(hours=1)
    await st.put(jobs.INPUT, "1", {"state": FAILED, "failed_at": jobs.stamp(end), "failed_why": limits.why("media")})
    for hours in range(0, 60, 2):
        now = end + timedelta(hours=hours)
        assert await stuck_signal.signal(await failed.find_failed(now, stuck_signal.SCAN), now) is None


@pytest.mark.asyncio
async def test_a_failed_reading_of_an_open_question_is_named_although_its_input_is_decided(sqlite_db):
    now = utc_naive_now()
    await configure()
    ticket = await lease(1, at=jobs.stamp(now), revisit={"source": 2, "project": "personal"},
                         failures=limits.FAULTS - 1)
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "review": True})
    await jobs.retry(jobs.INPUT, ticket, KeyError("private"))
    [found] = await failed.find_failed(now + timedelta(seconds=5), stuck_signal.SCAN)
    assert found["stage"] == failed.REVISIT in stuck_signal.LABELS and "private" not in str(found)


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_a_broken_delivery_is_told_past_the_delivery(sqlite_db, monkeypatch, broken):
    if broken:
        monkeypatch.setattr(stuck_signal, "add_message", AsyncMock(side_effect=OSError("private")))
    items = [{"id": "9", "name": "карточка some-card", "mark": "9", "stage": "delivery_failed", "age_s": 1}]
    key = await stuck_signal.signal(items, utc_naive_now())
    [card] = await signalled()
    async with get_session() as db:
        sent = (await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == key))).all()
    assert card.task_id == key and {m.to_agent for m in sent} == (set() if broken else {"dot", "claude-duet"})


@pytest.mark.asyncio
async def test_check_names_a_failed_input_once(sqlite_db):
    now = utc_naive_now()
    await configure()
    await add(sqlite_db, event(1, received_at=now - timedelta(minutes=20)))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    await st.put(jobs.INPUT, "1", {"state": FAILED, "failed_at": jobs.stamp(now), "failed_why": "x"})
    assert await stuck_signal.check()
    [card] = await signalled()
    assert card.next_action.count("№1") == 1


@pytest.mark.asyncio
async def test_long_names_fit_into_the_card(sqlite_db):
    now = utc_naive_now()
    items = [{"id": n, "name": "карточка " + "x" * 120, "mark": str(n), "why": "сбой " + "E" * 40 + str(n),
              "stage": "delivery_failed", "age_s": 1} for n in range(40)]
    assert await stuck_signal.signal(items, now)
    [card] = await signalled()
    assert len(card.next_action) <= 2000 and "Ещё" in card.next_action


@pytest.mark.asyncio
async def test_failed_input_is_shown_and_repeated_by_hand(sqlite_db):
    await configure()
    await add(sqlite_db, event(1))
    await st.put(repo.RECEIPT, "1", {"decision": "pending"})
    limited = {"state": FAILED, "at": jobs.stamp(NOW), "rechecks": 51, "manual_review": True, "failed_why": "x"}
    await st.put(jobs.INPUT, "1", limited)
    [entry] = (await recovery.backlog())["items"]
    assert entry["can_retry"] and "повторы закончились" in entry["reason"]
    await recovery.retry_one(1)
    assert "rechecks" not in await st.find(jobs.INPUT, "1")


@pytest.mark.asyncio
async def test_answer_and_media_text_resume_a_failed_input(sqlite_db):
    await configure()
    await add(sqlite_db, event(1), event(2))
    spent = {"state": FAILED, "at": jobs.stamp(NOW), "rechecks": 51, "failures": 15, "failed_at": jobs.stamp(NOW)}
    for ident in (1, 2):
        await lease(ident)
        await st.put(jobs.INPUT, str(ident), spent)
    await st.put(repo.RECEIPT, "2", {"decision": "pending", "reaction": MEDIA})
    async with get_session() as db:
        await request_clarification(db, 1, "Согласовать визит?")
        assert await answer_clarification(db, 1, "Да")
    assert await wake(2, MEDIA)
    for ident in ("1", "2"):
        resumed = await st.find(jobs.INPUT, ident)
        assert resumed["due"] and resumed["state"] != FAILED and resumed.get("rechecks", 0) <= 1
        assert not {"failures", "failed_at"} & resumed.keys()
