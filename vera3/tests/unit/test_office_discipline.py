"""O1: дисциплина — отметка ≤30 мин (напоминание → через 15 мин аренда снята) и «ленивый
агент» 15 мин (подтолкнуть → эскалировать → передать); тень только пишет журнал."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from vera_shared.db import (
    models_office_discipline,  # noqa: F401 — таблица для sqlite_db
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_discipline import OfficeDisciplineLogRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office.pick import discipline
from vera_shared.office.pick.rank import Pick
from vera_shared.room import task_progress, tasks, watchdog
from vera_shared.room.discipline_mode import discipline_mode
from vera_shared.room.discipline_rules import checkpoint_due, due_steps, rule_for
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

T0 = datetime(2026, 12, 19, 10, 0)
MIN = timedelta(minutes=1)


def test_checkpoint_never_waits_longer_than_30_minutes():
    assert checkpoint_due(T0, None) == T0 + 30 * MIN
    assert checkpoint_due(T0, T0 + 10 * MIN) == T0 + 10 * MIN
    assert checkpoint_due(T0, T0 + 5 * 60 * MIN) == T0 + 30 * MIN
    assert checkpoint_due(T0, T0 - MIN) == T0 + 30 * MIN


@pytest.mark.parametrize(("state", "rule"), [
    ("in_progress", "checkpoint"), ("stale_progress", "checkpoint"), ("blocked", "lazy"),
    ("unassigned", "lazy"), ("needs_owner", None), ("paused", None), ("waiting", None),
    ("lease_expired", None)])
def test_rule_for_state(state, rule):
    assert rule_for(state) == rule


def _names(rule, done, minutes):
    done_at = {name: T0 + at * MIN for name, at in done.items()}
    return [s.step for s in due_steps(rule, anchor=T0, next_checkpoint_at=None, done=done_at,
                                      now=T0 + minutes * MIN)]


def test_ladders_go_one_step_at_a_time():
    assert _names("checkpoint", {}, 29) == []
    assert _names("checkpoint", {}, 300) == ["remind"]
    assert _names("checkpoint", {"remind": 30}, 44) == []
    assert _names("checkpoint", {"remind": 30}, 45) == ["release"]
    assert _names("checkpoint", {"remind": 30, "release": 45}, 300) == []
    assert _names("lazy", {}, 14) == [] and _names("lazy", {}, 15) == ["nudge"]
    assert _names("lazy", {"nudge": 15}, 30) == ["escalate"]
    assert _names("lazy", {"nudge": 15, "escalate": 30}, 44) == []
    assert _names("lazy", {"nudge": 15, "escalate": 30}, 45) == ["handoff"]


def test_next_step_waits_its_gap_after_a_late_previous_step():
    assert _names("checkpoint", {"remind": 100}, 114) == []
    assert _names("checkpoint", {"remind": 100}, 115) == ["release"]
    assert _names("lazy", {"nudge": 50}, 64) == []
    assert _names("lazy", {"nudge": 50}, 65) == ["escalate"]


@pytest.mark.parametrize(("raw", "mode"), [(None, "shadow"), ("", "shadow"), (" ON ", "on"),
                                           ("off", "off")])
def test_mode(monkeypatch, raw, mode):
    if raw is None:
        monkeypatch.delenv("OFFICE_DISCIPLINE", raising=False)
    else:
        monkeypatch.setenv("OFFICE_DISCIPLINE", raw)
    assert discipline_mode() == mode


def test_mode_refuses_garbage(monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "live")
    with pytest.raises(ValueError):
        discipline_mode()


class Router:
    def __init__(self, target: str | None = "li_next") -> None:
        self.target, self.excluded = target, []

    async def choose(self, project, now, *, task_type="default", exclude=frozenset()):
        self.excluded.append(exclude)
        return Pick("picked", (self.target,)) if self.target else Pick("no_access")


async def _row(task_id: str) -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, ("main", task_id))


async def _log(task_id: str) -> list[tuple[str, str, str, str | None]]:
    async with get_session() as s:
        rows = (await s.execute(select(OfficeDisciplineLogRow).where(
            OfficeDisciplineLogRow.task_id == task_id).order_by(OfficeDisciplineLogRow.id))).scalars()
        return [(r.rule, r.step, r.mode, r.target) for r in rows]


async def _messages(task_id: str) -> list[tuple[str | None, str]]:
    async with get_session() as s:
        rows = (await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.task_id == task_id).order_by(RoomMessageRow.created_at))).scalars()
        return [(m.to_agent, m.body) for m in rows]



@pytest.mark.asyncio
async def test_shadow_only_writes_the_log(sqlite_db, monkeypatch):
    monkeypatch.delenv("OFFICE_DISCIPLINE", raising=False)
    await tasks.claim(room="main", task_id="D1", agent="claude", lease_seconds=14400)
    now = utc_naive_now()
    router = Router()
    assert await discipline.discipline_pass(router, now + 31 * MIN) == [("main", "D1", "remind")]
    assert await discipline.discipline_pass(router, now + 31 * MIN) == []
    assert await discipline.discipline_pass(router, now + 47 * MIN) == [("main", "D1", "release")]
    assert await _log("D1") == [("checkpoint", "remind", "shadow", None),
                                ("checkpoint", "release", "shadow", "li_next")]
    row = await _row("D1")
    assert (row.status, row.lease_holder) == ("in_progress", "claude")
    assert await _messages("D1") == []


@pytest.mark.asyncio
async def test_on_reminds_then_releases_and_offers_the_next(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "on")
    claimed = await tasks.claim(room="main", task_id="D2", agent="claude", lease_seconds=14400)
    now = utc_naive_now()
    await discipline.discipline_pass(Router(), now + 31 * MIN)
    assert (await _messages("D2"))[0][0] == "claude"
    router = Router()
    await discipline.discipline_pass(router, now + 46 * MIN)
    row = await _row("D2")
    assert (row.status, row.lease_holder, row.fencing_token) == ("open", None,
                                                                 claimed["fencing_token"])
    assert "li_next" in (await _messages("D2"))[-1][1]
    assert router.excluded == [frozenset()]  # claim без экземпляра: исключать некого


@pytest.mark.asyncio
async def test_progress_moves_the_anchor(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "on")
    claimed = await tasks.claim(room="main", task_id="D3", agent="claude", lease_seconds=14400)
    await task_progress.progress(room="main", task_id="D3", agent="claude",
                                 fencing_token=claimed["fencing_token"], result="шаг")
    now = utc_naive_now()
    assert await discipline.discipline_pass(Router(), now + 20 * MIN) == []


@pytest.mark.asyncio
async def test_blocked_holder_is_nudged_escalated_and_handed_over(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "on")
    claimed = await tasks.claim(room="main", task_id="D4", agent="claude", lease_seconds=14400)
    await task_progress.set_state(room="main", task_id="D4", agent="claude",
                                  fencing_token=claimed["fencing_token"], state="blocked",
                                  reason="нет доступа")
    now = utc_naive_now()
    steps = [await discipline.discipline_pass(Router(None), now + m * MIN) for m in (16, 31, 46)]
    assert [s[0][2] for s in steps] == ["nudge", "escalate", "handoff"]
    row = await _row("D4")
    assert (row.status, row.lease_holder) == ("open", None)
    to = [m[0] for m in await _messages("D4")]
    assert to == ["claude", None, None]
    assert "нет" in (await _messages("D4"))[-1][1]


@pytest.mark.asyncio
async def test_open_card_ladder_and_parked_cards(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "shadow")
    await open_task(room="main", task_id="D5", agent="claude", title="t", paths=None,
                    project="Vera", auto_pickup=True, next_action="сделать", responsible="claude")
    await open_task(room="main", task_id="D6", agent="claude", title="t", paths=None,
                    project="Vera", auto_pickup=False, waiting_reason="ждёт решения",
                    responsible="claude")
    now = utc_naive_now()
    assert await discipline.discipline_pass(Router(), now + 16 * MIN) == [("main", "D5", "nudge")]


@pytest.mark.asyncio
async def test_off_does_nothing_and_on_silences_watchdog_checkpoints(sqlite_db, monkeypatch):
    await tasks.claim(room="main", task_id="D7", agent="claude", lease_seconds=14400)
    later = utc_naive_now() + 31 * MIN
    monkeypatch.setenv("OFFICE_DISCIPLINE", "off")
    assert await discipline.discipline_pass(Router(), later) == []
    monkeypatch.setenv("OFFICE_DISCIPLINE", "on")
    assert (await watchdog.run_once(later))["actions"] == []
    monkeypatch.setenv("OFFICE_DISCIPLINE", "shadow")
    assert (await watchdog.run_once(later))["actions"] == [("main", "D7", "watchdog_action")]


@pytest.mark.asyncio
async def test_one_failing_card_does_not_stop_the_rest(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "shadow")
    await tasks.claim(room="main", task_id="D8", agent="claude", lease_seconds=14400)
    await tasks.claim(room="main", task_id="D9", agent="claude", lease_seconds=14400)

    class Broken(Router):
        async def choose(self, project, now, **kw):
            raise RuntimeError("реестр лёг")

    later = utc_naive_now() + 50 * MIN
    await discipline.discipline_pass(Router(), utc_naive_now() + 31 * MIN)
    assert await discipline.discipline_pass(Broken(), later) == []
    assert len(await discipline.discipline_pass(Router(), later)) == 2


async def _snapshot(task_ids: list[str]) -> tuple:
    from vera_shared.db.models_room import RoomTaskEventRow
    async with get_session() as s:
        rows = (await s.execute(select(RoomTaskRow).where(
            RoomTaskRow.task_id.in_(task_ids)).order_by(RoomTaskRow.task_id))).scalars()
        tasks_state = [(r.status, r.lease_holder, r.lease_until, r.fencing_token, r.updated_at,
                        r.pending_handoff_to, r.holder_instance) for r in rows]
        events = len((await s.execute(select(RoomTaskEventRow.id))).all())
        messages = len((await s.execute(select(RoomMessageRow.id))).all())
    return tasks_state, events, messages


@pytest.mark.asyncio
async def test_shadow_full_ladders_change_no_task_lease_handoff_or_message(sqlite_db, monkeypatch):
    """Тень проходит обе лестницы до передачи и не трогает ни задач, ни аренд, ни журнала
    карточек, ни Комнаты: пишет только office_discipline_log."""
    monkeypatch.setenv("OFFICE_DISCIPLINE", "shadow")
    await tasks.claim(room="main", task_id="S1", agent="claude", lease_seconds=14400)
    blocked = await tasks.claim(room="main", task_id="S2", agent="claude", lease_seconds=14400)
    await task_progress.set_state(room="main", task_id="S2", agent="claude",
                                  fencing_token=blocked["fencing_token"], state="blocked",
                                  reason="нет доступа")
    await open_task(room="main", task_id="S3", agent="claude", title="t", paths=None,
                    project="Vera", auto_pickup=True, next_action="сделать", responsible="claude")
    ids = ["S1", "S2", "S3"]
    before = await _snapshot(ids)
    now = utc_naive_now()
    for minutes in range(0, 120, 5):
        await discipline.discipline_pass(Router(), now + minutes * MIN)
    assert await _snapshot(ids) == before
    steps = {t: [s for _, s, _, _ in await _log(t)] for t in ids}
    assert steps == {"S1": ["remind", "release"], "S2": ["nudge", "escalate", "handoff"],
                     "S3": ["nudge", "escalate", "handoff"]}


@pytest.mark.asyncio
async def test_shadow_steps_never_suppress_the_real_action_after_switching_on(sqlite_db, monkeypatch):
    """Карточка проходит тень, затем on на том же якоре: реальное действие ровно один раз."""
    claimed = await tasks.claim(room="main", task_id="M1", agent="claude", lease_seconds=14400)
    now = utc_naive_now()
    monkeypatch.setenv("OFFICE_DISCIPLINE", "shadow")
    assert await discipline.discipline_pass(Router(), now + 31 * MIN) == [("main", "M1", "remind")]
    assert await discipline.discipline_pass(Router(), now + 46 * MIN) == [("main", "M1", "release")]
    assert await _messages("M1") == []
    monkeypatch.setenv("OFFICE_DISCIPLINE", "on")
    assert await discipline.discipline_pass(Router(), now + 47 * MIN) == [("main", "M1", "remind")]
    assert await discipline.discipline_pass(Router(), now + 48 * MIN) == []  # теневой release не в счёт
    assert await discipline.discipline_pass(Router(), now + 61 * MIN) == []  # 15 мин после remind
    assert await discipline.discipline_pass(Router(), now + 63 * MIN) == [("main", "M1", "release")]
    assert await discipline.discipline_pass(Router(), now + 70 * MIN) == []
    row = await _row("M1")
    assert (row.status, row.lease_holder, row.fencing_token) == ("open", None,
                                                                 claimed["fencing_token"])
    assert [m[0] for m in await _messages("M1")] == ["claude", None]
    assert [(s, m) for _, s, m, _ in await _log("M1")] == [
        ("remind", "shadow"), ("release", "shadow"), ("remind", "on"), ("release", "on")]


@pytest.mark.asyncio
async def test_empty_renewal_moves_the_anchor(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_DISCIPLINE", "on")
    await tasks.claim(room="main", task_id="R1", agent="claude", lease_seconds=14400)
    now = utc_naive_now()
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "R1"))
        row.holder_seen_at = now + 25 * MIN
    assert await discipline.discipline_pass(Router(), now + 40 * MIN) == []
