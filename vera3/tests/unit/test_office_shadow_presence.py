"""Тень на каталоге присутствия: готов тот, кто был в комнате за 15 мин; проекты — из
допуска; help-* не маршрутизируются; боевой проход остаётся на реестре."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_dispatch,
    models_office_registry,
    models_office_routing,
    models_room,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch import live, shadow_presence, shadow_repo, wiring
from vera_shared.office.dispatch.presence import PresenceDirectory, PresenceIndex
from vera_shared.office.dispatch.shadow_presence import PresenceSample, WrittenRound
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _tiers(monkeypatch):
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary,dot:primary")


async def _world(*, claude_ago: timedelta | None, dot_ago: timedelta | None) -> None:
    now = utc_naive_now()
    await set_project_grants(room="main", project="office", principals=["claude", "dot"],
                             changed_by="test", reason="тень")
    await set_project_grants(room="main", project="personal", principals=["dot"],
                             changed_by="test", reason="тень")
    async with get_session() as s:
        s.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                   changed_by="test", reason="тень"))
        if claude_ago is not None:
            s.add(RoomMessageRow(room="main", message_id="m1", from_agent="claude", body="x",
                                 created_at=now - claude_ago))
        if dot_ago is not None:
            s.add(RoomTaskRow(room="main", task_id="d1", created_by="dot", status="open",
                              fencing_token=0, paths=[]))
            s.add(RoomTaskEventRow(room="main", task_id="d1", kind="progress", agent="dot",
                                   at=now - dot_ago))
        await s.commit()


@pytest.mark.usefixtures("sqlite_db")
async def test_recent_room_activity_makes_a_principal_ready_with_granted_projects():
    await _world(claude_ago=timedelta(minutes=3), dot_ago=timedelta(minutes=40))
    views = {v.executor_id: v for v in await PresenceDirectory("main").snapshots(datetime.now(UTC))}
    assert set(views) == {"presence:claude", "presence:dot"}
    assert views["presence:claude"].status == "ready"
    assert views["presence:claude"].projects_available == {"office"}
    assert views["presence:dot"].status == "offline"
    assert views["presence:dot"].projects_available == {"office", "personal"}
    assert await PresenceIndex().executors_of(frozenset({"claude", "vera"})) == {"presence:claude"}


@pytest.mark.usefixtures("sqlite_db")
async def test_presence_sample_ranks_present_candidates_registry_stays_empty(monkeypatch):
    await _world(claude_ago=timedelta(minutes=1), dot_ago=timedelta(minutes=2))
    monkeypatch.setenv(wiring.PRESENCE_ENV, "on")
    sample = wiring.presence_sample(datetime(2026, 12, 14, 9, 30, tzinfo=UTC))
    assert sample is not None
    assert sample.config == ("presence window=15m tiers=claude:primary,dot:primary "
                             "on_since=2026-12-14T09:30:00Z")
    now = datetime.now(UTC)
    office = await sample.router.decide(RouteContext("main", "t1", "Office", "default", 1), now)
    assert office.reason == "ranked"
    assert set(office.executor_ids) == {"presence:claude", "presence:dot"}
    personal = await sample.router.decide(
        RouteContext("main", "t2", "personal", "default", 1), now)
    assert personal.executor_ids == ("presence:dot",)
    registry = await wiring.shadow_router().decide(
        RouteContext("main", "t1", "Office", "default", 1), now)
    assert registry.reason in {"none_authorized", "none_eligible"} and not registry.executor_ids


@pytest.mark.usefixtures("sqlite_db")
async def test_nobody_in_the_room_is_none_eligible(monkeypatch):
    await _world(claude_ago=None, dot_ago=None)
    monkeypatch.setenv(wiring.PRESENCE_ENV, "on")
    sample = wiring.presence_sample()
    assert sample is not None
    outcome = await sample.router.decide(
        RouteContext("main", "t1", "Office", "default", 1), datetime.now(UTC))
    assert outcome.reason == "none_eligible"


async def test_presence_flag(monkeypatch):
    monkeypatch.delenv(wiring.PRESENCE_ENV, raising=False)
    assert wiring.presence_sample() is None
    monkeypatch.setenv(wiring.PRESENCE_ENV, " OFF ")
    assert wiring.presence_sample() is None
    monkeypatch.setenv(wiring.PRESENCE_ENV, "bogus")
    assert wiring.presence_enabled() is False
    monkeypatch.setenv(wiring.PRESENCE_ENV, "on")
    assert wiring.presence_enabled() is True


@pytest.mark.usefixtures("sqlite_db")
async def test_registry_candidates_keep_help_tasks():
    now = utc_naive_now()
    async with get_session() as s:
        for task_id in ("help-vc-1", "office-1"):
            s.add(RoomTaskRow(room="main", task_id=task_id, created_by="vera", status="open",
                              fencing_token=0, paths=[], project="Office", created_at=now))
        await s.commit()
        found = await shadow_repo.candidates(s, room="main", since=now - timedelta(minutes=5),
                                             now=now, dispatcher_agent="vera", limit=10)
    assert sorted(c.task_id for c in found) == ["help-vc-1", "office-1"]


def _candidate(task_id: str) -> shadow_repo.Candidate:
    return shadow_repo.Candidate("main", task_id, "Office", utc_naive_now(), None)


_AT = datetime(2026, 12, 14, 9, 0, 0)


def _round(n: int = 1) -> WrittenRound:
    return WrittenRound(1, n, _AT, _AT)


class _Router:
    def __init__(self, *, fail_on: frozenset[str] = frozenset(), delay: float = 0.0) -> None:
        self.fail_on, self.delay, self.calls = fail_on, delay, 0

    async def decide(self, ctx, now):
        from vera_shared.office.ports.router import RouteOutcome

        self.calls += 1
        await asyncio.sleep(self.delay)
        if ctx.task_id in self.fail_on:
            raise RuntimeError("presence directory broke")
        return RouteOutcome("ranked", 1, ("presence:claude",), 1)


class _NullSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def rows(monkeypatch) -> list[dict]:
    written: list[dict] = []

    async def record_presence(s, **values):
        written.append(values)
        return True

    monkeypatch.setattr(shadow_presence.shadow_repo, "record_presence", record_presence)
    monkeypatch.setattr(shadow_presence, "get_session", _NullSession)
    return written


async def test_presence_shares_the_round_key_and_measures_separately(rows):
    sample = PresenceSample(_Router(), "cfg")  # type: ignore[arg-type]
    assert await shadow_presence.presence_pass(sample, [(_candidate("t1"), [_round(1)])]) == 1
    [row] = rows
    assert (row["task_id"], row["offer_epoch"], row["round"], row["decided_at"]) == (
        "t1", 1, 1, _AT)
    assert row["reason"] == "ranked" and row["config"] == "cfg"
    assert row["measured_at"] is not None and row["measured_at"] != _AT


async def test_a_failing_card_is_an_error_row_and_the_pass_goes_on(rows):
    sample = PresenceSample(_Router(fail_on=frozenset({"t1"})), "cfg")  # type: ignore[arg-type]
    batch = [(_candidate("t1"), [_round()]), (_candidate("t2"), [_round()])]
    assert await shadow_presence.presence_pass(sample, batch) == 2
    assert [(r["task_id"], r["reason"]) for r in rows] == [
        ("t1", shadow_presence.ERROR), ("t2", "ranked")]


async def test_budget_is_per_pass_and_the_rest_is_skipped(rows, monkeypatch):
    monkeypatch.setattr(shadow_presence, "PRESENCE_BUDGET_S", 0.25)
    sample = PresenceSample(_Router(delay=0.1), "cfg")  # type: ignore[arg-type]
    batch = [(_candidate(f"t{i}"), [_round()]) for i in range(10)]
    started = asyncio.get_running_loop().time()
    decided = await shadow_presence.presence_pass(sample, batch)
    assert asyncio.get_running_loop().time() - started < 1.0
    assert 1 <= decided < 10
    skipped = [r for r in rows if r["reason"] == shadow_presence.SKIPPED]
    assert len(skipped) == 10 - decided and all(r["measured_at"] is None for r in skipped)
    assert sorted(r["task_id"] for r in rows) == sorted(f"t{i}" for i in range(10))


async def test_help_tasks_and_empty_rounds_never_reach_the_presence_router(rows):
    router = _Router()
    sample = PresenceSample(router, "cfg")  # type: ignore[arg-type]
    batch = [(_candidate("help-vc-1"), [_round()]), (_candidate("t1"), [])]
    assert await shadow_presence.presence_pass(sample, batch) == 0
    assert router.calls == 0 and rows == []


async def test_slow_presence_does_not_change_registry_count_or_rhythm(rows, monkeypatch):
    from vera_shared.office.dispatch import shadow

    monkeypatch.setattr(shadow_presence, "PRESENCE_BUDGET_S", 0.2)
    tasks = [_candidate(f"t{i}") for i in range(5)]
    loop = asyncio.get_running_loop()
    registry_at: list[float] = []

    async def candidates(*args, **kwargs):
        return tasks

    async def record_due(router, task):
        registry_at.append(loop.time())
        return [_round()]

    monkeypatch.setattr(shadow.shadow_repo, "candidates", candidates)
    monkeypatch.setattr(shadow, "_record_due", record_due)
    monkeypatch.setattr(shadow, "get_session", _NullSession)
    slow = PresenceSample(_Router(delay=5.0), "cfg")  # type: ignore[arg-type]
    started = loop.time()
    assert await shadow.shadow_pass(object(), presence=slow) == 5  # type: ignore[arg-type]
    assert len(registry_at) == 5 and registry_at[-1] - started < 0.05
    assert loop.time() - started < 0.2 + shadow_presence.SKIP_WRITE_S + 0.3
    assert all(r["reason"] == shadow_presence.SKIPPED for r in rows) and len(rows) == 5


async def test_both_passes_keep_the_registry_router(monkeypatch):
    seen: dict[str, tuple[object, object]] = {}

    async def shadow_pass(router, *, presence=None):
        seen["shadow"] = (router, presence)
        return 0

    async def live_pass(router):
        seen["live"] = (router, None)
        raise asyncio.CancelledError

    monkeypatch.setattr(live, "shadow_pass", shadow_pass)
    monkeypatch.setattr(live, "live_pass", live_pass)
    registry, sample = object(), object()
    with pytest.raises(asyncio.CancelledError):
        await live.run_forever(registry, sample)  # type: ignore[arg-type]
    assert seen == {"shadow": (registry, sample), "live": (registry, None)}
