"""The agent's own work estimate: asked for, never required, kept in the journal."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dashboard.console import task_estimate as estimates
from dashboard.console.queue_changes import queue_changes
from dashboard.console.queue_view import board_view
from dashboard.console.task_estimate import task_estimate, with_forecasts
from mcp.server.mcpserver.exceptions import ToolError
from vera_mcp import short_task_update
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import estimate, task_progress, task_wait, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = {"task_id": "est", "room": "main"}
NOW = datetime(2026, 12, 23, 12)


def ago(seconds):
    return NOW - timedelta(seconds=seconds)


async def log():
    return await task_progress.history(**KEY, since_id=None, limit=50)


async def report(**extra):
    return await task_progress.progress(**KEY, agent="dot", fencing_token=1,
                                        result="step", **extra)


async def test_estimate_is_asked_but_never_required(sqlite_db):
    held = await tasks.claim(**KEY, agent="dot", lease_seconds=600)
    assert held["estimate_hours"] is None
    assert held["estimate_hint"] == estimate.HINT_TAKE
    plain = await report()
    assert plain["estimate_hint"] == estimate.HINT_TAKE
    bad = await report(remaining_hours=0)
    assert bad["estimate_hours"] is None and bad["estimate_hint"] == estimate.HINT_BAD
    first = await report(remaining_hours="1,5")
    assert first["estimate_hours"] == 1.5 and "estimate_hint" not in first
    assert (await report())["estimate_hint"] == estimate.HINT_UPDATE
    with pytest.raises(ValueError, match="estimate_reason"):
        await report(remaining_hours=3)
    grown = await report(remaining_hours=4, estimate_reason=" tests failed ")
    assert grown["estimate_hours"] == 4 and "estimate_hint" not in grown
    data = (await log())[-1]["data"]
    assert data["previous_estimate_hours"] == 1.5
    assert data["estimate_reason"] == "tests failed"


async def test_estimate_on_claim(sqlite_db):
    held = await tasks.claim(**KEY, agent="dot", lease_seconds=600, estimate_hours=2)
    assert held["estimate_hours"] == 2 and "estimate_hint" not in held
    assert (await log())[-1]["data"]["estimate_hours"] == 2
    again = await tasks.claim(**KEY, agent="dot", lease_seconds=600, estimate_hours=1e9)
    assert again["estimate_hours"] == 2 and again["estimate_hint"] == estimate.HINT_BAD
    assert [e["kind"] for e in await log()] == ["created", "claimed"]


async def test_estimate_on_a_renewing_claim_is_kept_in_the_journal(sqlite_db):
    held = {**KEY, "agent": "dot", "lease_seconds": 600}
    await tasks.claim(**held, estimate_hours=2)
    assert (await tasks.claim(**held, estimate_hours=5))["estimate_hours"] == 5
    await tasks.claim(**held)
    events = await log()
    assert [e["kind"] for e in events] == ["created", "claimed", "metadata_updated"]
    assert events[-1]["data"] == {"metadata_changed": True, "estimate_hours": 5,
                                  "previous_estimate_hours": 2}


async def test_claim_confirms_the_pm_estimate_or_records_why_it_changed(sqlite_db):
    async with sqlite_db() as db:
        db.add(RoomTaskRow(**KEY, created_by="dot", status="open",
                           refs=[{"kind": "source", "ref": "office_pm:est"}]))
        db.add(ConsoleStudioItemRow(kind="office_pm", id="est",
                                    body={"project": None, "work_estimate": {"hours": 2, "reason": "Тесты"}}))
    args = {**KEY, "agent": "dot", "lease_seconds": 600}
    with pytest.raises(ValueError, match="estimate_reason"):
        await tasks.claim(**args, estimate_hours=3)
    assert await log() == []
    held = await tasks.claim(**args, estimate_hours=2)
    assert held["fencing_token"] == 1 and held["estimate_hours"] == 2
    await tasks.claim(**args, estimate_hours=3, estimate_reason="Дополнительная проверка")
    assert (await log())[-1]["data"]["estimate_reason"] == "Дополнительная проверка"


async def test_a_card_taken_without_an_estimate_starts_from_the_forecast_of_pm(sqlite_db):
    from vera_shared.office.pm_estimates import take_estimate

    async with sqlite_db() as db:
        db.add(RoomTaskRow(**KEY, created_by="dot", status="open",
                           refs=[{"kind": "source", "ref": "office_pm:est"}]))
        db.add(ConsoleStudioItemRow(kind="office_pm", id="est",
                                    body={"project": None, "work_estimate": {"hours": 2.5, "reason": "Тесты"}}))
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, (KEY["room"], KEY["task_id"]))
        assert await take_estimate(db, row) == {"previous_estimate_hours": None, "estimate_hours": 2.5,
                                                "estimate_reason": "Тесты", "estimate_source": "pm"}
        assert row.estimate_hours == 2.5 and await take_estimate(db, row) == {}
        bare = RoomTaskRow(room="main", task_id="bare", created_by="dot", status="open")
        assert await take_estimate(db, bare) == {} and bare.estimate_hours is None


async def test_progress_requires_a_reason_only_to_increase_the_remaining_pm_estimate(sqlite_db):
    async with sqlite_db() as db:
        db.add(RoomTaskRow(**KEY, created_by="dot", status="open",
                           refs=[{"kind": "source", "ref": "office_pm:est"}]))
        db.add(ConsoleStudioItemRow(kind="office_pm", id="est",
                                    body={"project": None, "work_estimate": {"hours": 2, "reason": "Тесты"}}))
    await tasks.claim(**KEY, agent="dot", lease_seconds=600)
    first = await report(remaining_hours=2)
    await task_wait.wait(**KEY, agent="dot", fencing_token=1, until_seconds=300, reason="Ждём CI")
    with pytest.raises(ValueError, match="estimate_reason"):
        await report(remaining_hours=2.5)
    assert (await log())[-1]["kind"] == "waiting"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, (KEY["room"], KEY["task_id"]))
        assert row.estimate_hours == 2 and row.waiting_reason == "Ждём CI"
        assert row.last_progress_at.isoformat() == first["last_progress_at"]
    assert (await report(remaining_hours=1.5))["estimate_hours"] == 1.5
    assert "estimate_reason" not in (await log())[-1]["data"]
    assert (await report(remaining_hours=2.5, estimate_reason="Нужна проверка формы"))["estimate_hours"] == 2.5
    assert (await log())[-1]["data"]["estimate_reason"] == "Нужна проверка формы"


async def test_changing_only_the_estimate_preserves_the_wait_and_progress(sqlite_db, monkeypatch):
    monkeypatch.setattr(short_task_update, "client_of", lambda ctx: "dot")
    monkeypatch.setattr(short_task_update, "after_write", AsyncMock(return_value={}))
    await tasks.claim(**KEY, agent="dot", lease_seconds=600)
    previous = await report()
    waiting = await task_wait.wait(**KEY, agent="dot", fencing_token=1, until_seconds=300, reason="Ждём выдачи")
    args = {"task_id": KEY["task_id"], "ctx": None, "fencing_token": 1}

    for hours in (2, 1.5):
        answer = await short_task_update.task_update(**args, remaining_hours=hours)
        assert answer["waiting_until"] == waiting["waiting_until"]
    before_growth = await log()
    assert [event["data"]["previous_estimate_hours"] for event in before_growth[-2:]] == [None, 2]
    assert [event["data"]["estimate_hours"] for event in before_growth[-2:]] == [2, 1.5]
    with pytest.raises(ToolError):
        await short_task_update.task_update(**args, remaining_hours=3)
    with pytest.raises(ToolError, match="estimate_reason"):
        await short_task_update.task_update(**args, progress="Готов этап", remaining_hours=3)
    assert await log() == before_growth
    answer = await short_task_update.task_update(**args, remaining_hours=3, estimate_reason="Уточнены проверки")
    assert answer["waiting_until"] == waiting["waiting_until"]
    assert (await short_task_update.task_update(**args, remaining_hours=3))["waiting_until"] == waiting["waiting_until"]

    events = await log()
    assert [event["kind"] for event in events[-2:]] == ["metadata_updated", "metadata_updated"]
    assert events[-2]["data"]["previous_estimate_hours"] == 1.5
    assert events[-2]["data"]["estimate_hours"] == 3
    assert events[-2]["data"]["estimate_reason"] == "Уточнены проверки"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, (KEY["room"], KEY["task_id"]))
        assert row.last_progress_at.isoformat() == previous["last_progress_at"]
        assert row.waiting_reason == "Ждём выдачи"


@pytest.mark.parametrize(("expired", "reason", "cleared"), [
    (True, "Отложенная работа", True),
    (False, "Отложенная работа", False),
    (True, "depends_on=build", False),
])
async def test_resume_clears_only_expired_unlinked_holder_wait(sqlite_db, expired, reason, cleared):
    await tasks.claim(**KEY, agent="dot", lease_seconds=600, estimate_hours=2)
    held = {**KEY, "agent": "dot", "fencing_token": 1}
    await task_wait.wait(**held, until_seconds=300, reason=reason)
    if expired:
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, (KEY["room"], KEY["task_id"]))
            row.waiting_until = utc_naive_now() - timedelta(seconds=1)

    state = await task_progress.set_state(**held, state="resumed", reason="Продолжаю работу")

    assert (state["waiting_until"] is None) == cleared
    assert state["waiting_reason"] == (None if cleared else reason)
    if cleared:
        assert (await board_view(utc_naive_now())).items[0].board_stage == "work"


def card(status="in_progress", hours=1.0, **extra):
    return RoomTaskRow(room="main", task_id="est", created_by="dot", status=status,
                       estimate_hours=hours, **extra)


def event(seconds, kind, **data):
    agent = "dot"
    return RoomTaskEventRow(room="main", task_id="est", kind=kind, agent=agent,
                            session="s", data=data, at=ago(seconds), fencing_token=1)


def ran(began, ended, number=100):
    """A finished run of the session: the only proof of work."""
    marks = {"start": {"stage": "work"}, "stop": {"run_id": number, "usage": []}}
    return [RoomTaskEventRow(id=number + place, room="main", task_id="est", kind="metadata_updated", agent="dot", session="s",
                             at=ago(seconds), fencing_token=1, data={"session_run": {"state": state, "instance": "", **marks[state]}})
            for place, (state, seconds) in enumerate((("start", began), ("stop", ended)))]


async def view(sqlite_db, row, *events):
    async with sqlite_db() as db:
        db.add_all([row, *events])
        await db.flush()
        return await task_estimate(db, row, NOW)


async def test_card_counts_work_and_keeps_waiting_apart(sqlite_db):
    result = await view(
        sqlite_db, card(lease_until=NOW + timedelta(hours=1)),
        event(7200, "claimed", estimate_hours=2.0, previous_estimate_hours=None),
        event(5400, "waiting", until_seconds=1800),
        event(3600, "progress", estimate_hours=1.0, previous_estimate_hours=2.0,
              estimate_reason="half done"),
        event(1800, "handoff_offer", estimate_hours=9.0))
    assert result.first_hours == 2 and [p.hours for p in result.history] == [2, 1]
    assert result.history[1].reason == "half done"
    # an hour in hand without a run is not an hour of work: the estimate has nothing to be compared with
    assert result.remaining_seconds is None and result.unmarked_seconds == 3600 and result.ready_at is None
    assert [(w.kind, w.seconds) for w in result.waits] == [("waiting", 1800)]


async def test_ready_time_follows_the_remaining_work(sqlite_db):
    result = await view(
        sqlite_db, card(lease_until=NOW + timedelta(hours=1)),
        event(900, "claimed", estimate_hours=1.0, previous_estimate_hours=None), *ran(890, 10))
    assert (result.remaining_seconds, result.unmarked_seconds) == (2720, 0)
    assert result.ready_at == NOW + timedelta(seconds=2720)


async def test_only_paired_runs_are_taken_off_the_estimate(sqlite_db):
    """Two runs of ten minutes with a gap of twenty: 20 minutes of work and 20 unknown, so the rest is an upper bound."""
    result = await view(
        sqlite_db, card(lease_until=NOW + timedelta(hours=1)),
        event(2400, "claimed", estimate_hours=1.0, previous_estimate_hours=None),
        *ran(2400, 1800), *ran(600, 0, 200))
    assert (result.remaining_seconds, result.unmarked_seconds, result.ready_at) == (2400, 1200, None)


async def test_an_unfinished_run_is_not_taken_off_the_estimate(sqlite_db):
    result = await view(
        sqlite_db, card(lease_until=NOW + timedelta(hours=1)),
        event(900, "claimed", estimate_hours=1.0, previous_estimate_hours=None), ran(890, 10)[0])
    assert (result.remaining_seconds, result.unmarked_seconds, result.ready_at) == (None, 900, None)


async def test_the_time_after_a_silent_lease_is_named_unknown(sqlite_db):
    result = await view(
        sqlite_db, card(lease_until=ago(1800)),
        event(3600, "claimed", estimate_hours=1.0, previous_estimate_hours=None), *ran(3600, 3000))
    assert (result.remaining_seconds, result.unmarked_seconds, result.ready_at) == (3000, 1200, None)


@pytest.mark.parametrize("waiting_until", [None, ago(60)])
async def test_a_fresh_estimate_is_the_whole_remainder(sqlite_db, waiting_until):
    result = await view(
        sqlite_db, card(lease_until=NOW + timedelta(hours=1), waiting_until=waiting_until),
        event(30, "claimed", estimate_hours=1.0, previous_estimate_hours=None))
    assert result.remaining_seconds == 3600 and result.ready_at == NOW + timedelta(hours=1)


async def test_remaining_work_does_not_turn_a_wait_deadline_into_a_forecast(sqlite_db):
    until = NOW + timedelta(hours=2)
    result = await view(
        sqlite_db, card(lease_until=until, waiting_until=until),
        event(900, "claimed", estimate_hours=1.0, previous_estimate_hours=None), *ran(900, 1),
        event(0, "waiting", until_seconds=7200))
    assert result.ready_at is None and result.remaining_seconds > 0


@pytest.mark.parametrize(("extra", "build"), [
    ({}, 1), ({"status": "blocked"}, 0), ({"waiting_until": NOW + timedelta(hours=1)}, 0),
    ({"waiting_decision_owner": "owner"}, 0), ({"lease_until": ago(5)}, 0), ({"status": "done"}, 0)])
async def test_the_forecast_equals_the_estimate_of_the_card_and_skips_cards_without_it(sqlite_db, monkeypatch, extra, build):
    built = []
    monkeypatch.setattr(estimates, "timeline", lambda *a, real=estimates.timeline: built.append(1) or real(*a))
    row = card(lease_holder="dot", **{"lease_until": NOW + timedelta(hours=2), **extra})
    expected = (await view(sqlite_db, row, event(900, "claimed", estimate_hours=1.0, previous_estimate_hours=None),
                           *ran(890, 10))).ready_at
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="plain", created_by="dot", status="in_progress", estimate_hours=1.0,
                           lease_holder="dot", lease_until=NOW + timedelta(hours=2)))
    async with sqlite_db() as db:
        rows = [await db.get(RoomTaskRow, ("main", key)) for key in ("est", "plain")]
    items = [SimpleNamespace(board_stage="work", holder=True, forecast_at=None) for _ in rows]
    built.clear()
    await with_forecasts(items, rows, NOW)
    assert [item.forecast_at for item in items] == [expected, None] and (expected is not None) == bool(build)
    assert len(built) == build  # у карточки без записанной оценки отрезки не строятся


async def test_forecast_is_shared_by_the_board_and_its_delta(sqlite_db):
    until = NOW + timedelta(hours=2)
    async with sqlite_db() as db:
        db.add(card(created_at=ago(120), lease_holder="dot", lease_until=until, last_progress_at=ago(30)))
        db.add(event(30, "claimed", estimate_hours=1.0, previous_estimate_hours=None))
    board = (await board_view(NOW)).items[0]
    delta = (await queue_changes(0, NOW, active_only=True)).items[0]
    assert board.forecast_at == delta.forecast_at == NOW + timedelta(hours=1)

    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, (KEY["room"], KEY["task_id"]))
        row.waiting_until = until
        row.waiting_reason = "Ожидаем внешнее событие"
        db.add(event(0, "waiting", until_seconds=7200))
    waiting = (await board_view(NOW)).items[0]
    assert waiting.remaining_hours == 1 and waiting.forecast_at is None


async def test_closed_card_shows_first_estimate_only(sqlite_db):
    result = await view(sqlite_db, card("done", hours=None))
    assert result.closed and result.first_hours is None
    assert result.remaining_seconds is None and result.history == []
