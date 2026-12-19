"""Теневой диспетчер Офиса v2 и замер SLA на живом Postgres.

Два прохода сразу и проход после рестарта не дублируют раунд (уникальность в БД);
задача у исполнителя в тень не попадает; у старого диспетчера — попадает с меткой.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import (  # noqa: F401
        models,
        models_office,
        models_office_dispatch,
        models_room,
    )
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


class Router:
    def __init__(self) -> None:
        self.calls = 0

    async def decide(self, ctx, now):
        from vera_shared.office.ports.router import RouteOutcome
        self.calls += 1
        await asyncio.sleep(0)
        return RouteOutcome("ranked", 2, ("li_a", "li_b"))


async def _task(get_session, task_id: str, *, age_s: float = 0, holder: str | None = None,
                status: str = "open") -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now
    now = utc_naive_now()
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id=task_id, created_by="dot", status=status,
                          fencing_token=1 if holder else 0, paths=[], project="Vera",
                          created_at=now - timedelta(seconds=age_s),
                          lease_holder=holder,
                          lease_until=now + timedelta(minutes=5) if holder else None))


async def _rounds(get_session, task_id: str) -> list[tuple[int, str | None]]:
    from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow as R
    async with get_session() as s:
        return list((await s.execute(select(R.round, R.legacy_holder).where(
            R.task_id == task_id).order_by(R.round))).all())


async def test_due_rounds_are_written_once_even_with_concurrent_passes(pg_db, monkeypatch):
    from vera_shared.office.dispatch import shadow

    await _task(pg_db, "fresh")
    await _task(pg_db, "late", age_s=11)
    router = Router()
    counts = await asyncio.gather(*(shadow.shadow_pass(router) for _ in range(4)))
    assert sum(counts) == 1 + 3
    assert [r for r, _ in await _rounds(pg_db, "fresh")] == [1]
    assert [r for r, _ in await _rounds(pg_db, "late")] == [1, 2, 3]
    assert await shadow.shadow_pass(router) == 0  # «рестарт»: всё уже записано

    real_now = shadow.utc_naive_now
    monkeypatch.setattr(shadow, "utc_naive_now", lambda: real_now() + timedelta(seconds=16))
    assert await shadow.shadow_pass(router) == 3 + 1
    assert [r for r, _ in await _rounds(pg_db, "fresh")] == [1, 2, 3, 4]
    async with pg_db() as s:
        dispatch_rows = (await s.execute(text(
            "SELECT count(*) FROM office_task_dispatch"))).scalar_one()
        leases = (await s.execute(text(
            "SELECT count(*) FROM room_tasks WHERE lease_holder IS NOT NULL "
            "OR fencing_token <> 0"))).scalar_one()
        row = (await s.execute(text(
            "SELECT reason, rule_version, executor_ids, due_at < decided_at "
            "FROM office_dispatch_shadow WHERE task_id='late' AND round=3"))).one()
    assert (dispatch_rows, leases) == (0, 0)  # тень не создаёт эпох оферов и аренд
    assert tuple(row) == ("ranked", 2, ["li_a", "li_b"], True)


async def test_only_waiting_tasks_of_the_window_are_shadowed(pg_db):
    from vera_shared.office.dispatch import shadow

    await _task(pg_db, "held-by-executor", holder="claude")
    await _task(pg_db, "held-by-old-dispatcher", holder="vera")
    await _task(pg_db, "finished", status="done")
    await _task(pg_db, "blocked", status="blocked")
    await _task(pg_db, "too-old", age_s=3600)
    await shadow.shadow_pass(Router())
    assert await _rounds(pg_db, "held-by-executor") == []
    assert await _rounds(pg_db, "held-by-old-dispatcher") == [(1, "vera")]
    assert await _rounds(pg_db, "finished") == []
    assert await _rounds(pg_db, "blocked") == []
    assert await _rounds(pg_db, "too-old") == []


async def test_sla_window_counts_only_executor_capture(pg_db):
    from vera_shared.db.models_room import RoomTaskEventRow
    from vera_shared.office.sla_service import sla_window
    from vera_shared.timeutil import utc_naive_now

    base = utc_naive_now() - timedelta(minutes=10)
    for task_id in ("fast", "slow", "none"):
        await _task(pg_db, task_id, age_s=600)
    async with pg_db() as s:
        await s.execute(text("UPDATE room_tasks SET created_at = :at"), {"at": base})
        s.add(RoomTaskEventRow(room="main", task_id="fast", kind="claimed", agent="vera",
                               at=base + timedelta(seconds=1)))
        s.add(RoomTaskEventRow(room="main", task_id="fast", kind="handoff_accept",
                               agent="claude", at=base + timedelta(seconds=4)))
        s.add(RoomTaskEventRow(room="main", task_id="slow", kind="claimed", agent="codex",
                               at=base + timedelta(seconds=40)))
        s.add(RoomTaskEventRow(room="main", task_id="none", kind="progress", agent="dot",
                               at=base + timedelta(seconds=2)))
    report = await sla_window(since=base - timedelta(minutes=1), until=utc_naive_now())
    d = report["dispatch"]
    assert (d["tasks"], d["captured"], d["within_target"]) == (3, 2, 1)
    assert d["p50_s"] == pytest.approx(4, abs=0.01) and d["meets_target"] is False
    assert report["full"]["tasks"] == 3
    async with pg_db() as s:
        assert (await s.execute(select(func.count()).select_from(RoomTaskEventRow))
                ).scalar_one() == 4


class FlakyRouter:
    """Первая задача роняет Router, вторая вешает его, третья отвечает."""

    async def decide(self, ctx, now):
        from vera_shared.office.ports.router import RouteOutcome
        if ctx.task_id == "boom":
            raise RuntimeError("router down")
        if ctx.task_id == "hang":
            await asyncio.sleep(30)
        return RouteOutcome("ranked", 1, ("li_a",))


async def test_router_failure_on_one_task_does_not_hold_the_rest(pg_db):
    from vera_shared.office.dispatch import shadow

    for task_id in ("boom", "hang", "fine"):
        await _task(pg_db, task_id)
    started = asyncio.get_running_loop().time()
    assert await shadow.shadow_pass(FlakyRouter()) == 3
    assert asyncio.get_running_loop().time() - started < 5
    async with pg_db() as s:
        reasons = dict((await s.execute(text(
            "SELECT task_id, reason FROM office_dispatch_shadow"))).all())
    assert reasons == {"boom": "router_error", "hang": "router_timeout", "fine": "ranked"}


async def test_shadow_with_sol_router_writes_only_the_shadow_table(pg_db):
    from vera_shared.office.dispatch import shadow
    from vera_shared.office.dispatch.route_adapter import SolRouter
    from vera_shared.office.routing.policy import ExecutorSnapshot, RoutingRule
    from vera_shared.timeutil import utc_naive_now

    class Policy:
        async def authorized(self, room, project):
            from vera_shared.office.ports.routing_policy import Authorization
            # порт получает канонический ключ проекта (project_key), не сырое имя задачи
            return Authorization(frozenset({"li_a"}) if project == "vera" else frozenset(), 3)

    class Rules:
        async def rules(self, task_type):
            return (RoutingRule("default", 4, ("primary",)),)

    class Directory:
        async def snapshots(self, now):
            ready = utc_naive_now() + timedelta(seconds=30)  # naive, как из БД
            return (ExecutorSnapshot("li_a", "primary", "ready", "ok", ready,
                                     frozenset({"Vera"}), 0, 1),
                    ExecutorSnapshot("li_b", "primary", "ready", "ok", ready,
                                     frozenset({"Vera"}), 0, 1))

    await _task(pg_db, "routed")
    async with pg_db() as s:
        await s.execute(text("INSERT INTO room_tasks (room, task_id, created_by, status, "
                             "fencing_token, paths, priority, refs, depends_on, auto_pickup) "
                             "VALUES ('main', 'no-project', 'dot', 'open', 0, '[]', 2, '[]', "
                             "'[]', false)"))
    router = SolRouter(room="main", projects=frozenset({"Vera"}), policy=Policy(),
                       rules=Rules(), directory=Directory())
    assert await shadow.shadow_pass(router) == 2
    async with pg_db() as s:
        rows = dict((await s.execute(text(
            "SELECT task_id, reason || ':' || coalesce(rule_version::text, '-') || ':' "
            "|| executor_ids::text FROM office_dispatch_shadow"))).all())
        live = (await s.execute(text(
            "SELECT (SELECT count(*) FROM office_task_dispatch) + (SELECT count(*) FROM "
            "room_tasks WHERE lease_holder IS NOT NULL) + (SELECT count(*) FROM "
            "room_messages)"))).scalar_one()
    assert rows == {"routed": 'ranked:4:["li_a"]', "no-project": "unknown_project:-:[]"}
    assert live == 0


async def test_shadow_batch_skips_recorded_rounds_but_live_does_not(pg_db, monkeypatch):
    from vera_shared.office.dispatch import shadow, shadow_repo
    from vera_shared.timeutil import utc_naive_now

    monkeypatch.setattr(shadow, "BATCH", 2)
    for i in range(3):
        await _task(pg_db, f"task-{i}", age_s=30 - i)
    router = Router()
    assert await shadow.shadow_pass(router) == 8
    assert await shadow.shadow_pass(router) == 4
    assert await shadow.shadow_pass(router) == 0
    assert [r for r, _ in await _rounds(pg_db, "task-2")] == [1, 2, 3, 4]
    now = utc_naive_now()
    async with pg_db() as s:
        live = await shadow_repo.candidates(
            s, room="main", since=now - shadow.WINDOW, now=now,
            dispatcher_agent=shadow.DISPATCHER_AGENT, limit=2)
    assert [row.task_id for row in live] == ["task-0", "task-1"]


async def test_shadow_batch_reaches_task_51_on_the_second_pass(pg_db, monkeypatch):
    from vera_shared.db.models_office_dispatch import (
        OfficeDispatchShadowRow as Decision,
    )
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import shadow
    from vera_shared.timeutil import utc_naive_now

    start = utc_naive_now()
    async with pg_db() as s:
        s.add_all(RoomTaskRow(room="main", task_id=f"t{i:02}", created_by="dot",
                              created_at=start + timedelta(microseconds=i))
                  for i in range(1, 81))

    router = Router()
    now = start
    monkeypatch.setattr(shadow, "utc_naive_now", lambda: now)
    written = []
    for second in range(1, 62):
        now = start + timedelta(seconds=second)
        written.append(await shadow.shadow_pass(router))

    async with pg_db() as s:
        first = await s.scalar(select(func.min(Decision.decided_at)).where(Decision.task_id == "t51"))
        count = await s.scalar(select(func.count()).select_from(Decision))
    assert first == start + timedelta(seconds=2)
    assert count == 320
    assert written[:2] == [50, 30]
    assert sum(written) == router.calls == 320
    assert await shadow.shadow_pass(router) == 0


async def test_shadow_fills_missing_round_in_new_epoch(pg_db, monkeypatch):
    from vera_shared.db.models_office_dispatch import (
        OfficeDispatchShadowRow as Decision,
    )
    from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
    from vera_shared.office.dispatch import shadow
    from vera_shared.timeutil import utc_naive_now

    await _task(pg_db, "reopened", age_s=20)
    now = utc_naive_now()
    monkeypatch.setattr(shadow, "utc_naive_now", lambda: now)
    router = Router()
    assert await shadow.shadow_pass(router) == 4
    async with pg_db() as s:
        s.add(OfficeTaskDispatchRow(room="main", task_id="reopened", offer_epoch=2))
        s.add_all(Decision(room="main", task_id="reopened", offer_epoch=2, round=n,
                           due_at=now, decided_at=now, reason="ranked") for n in (1, 3, 4))
    assert await shadow.shadow_pass(router) == 1
    assert await shadow.shadow_pass(router) == 0
    async with pg_db() as s:
        rounds = await s.scalars(select(Decision.round).where(Decision.offer_epoch == 2))
        assert sorted(rounds) == [1, 2, 3, 4]


async def test_later_decision_cannot_hide_an_earlier_due_round(pg_db, monkeypatch):
    from vera_shared.db.models_office_dispatch import OfficeDispatchShadowRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import shadow
    from vera_shared.timeutil import utc_naive_now

    start = utc_naive_now()
    later = start + timedelta(seconds=5)
    async with pg_db() as s:
        s.add(RoomTaskRow(room="main", task_id="gap", created_by="dot", created_at=start))
        s.add(OfficeDispatchShadowRow(room="main", task_id="gap", offer_epoch=1, round=2,
                                      due_at=later, decided_at=later, reason="ranked"))
    now = start
    monkeypatch.setattr(shadow, "utc_naive_now", lambda: now)
    router = Router()
    assert await shadow.shadow_pass(router) == 1
    assert await _rounds(pg_db, "gap") == [(1, None), (2, None)]
    now = later
    assert await shadow.shadow_pass(router) == 0


async def test_shadow_with_pick_router_writes_only_the_shadow_table(pg_db):
    """O1: теневой проход на agents.pick не трогает задачи, аренды, офферы и сообщения; в
    ответе только исполнитель с доказанным доступом к проекту задачи."""
    from vera_shared.office.dispatch import shadow
    from vera_shared.office.pick.rank import PickCandidate
    from vera_shared.office.pick.router import PickRouter
    from vera_shared.office.routing.policy import RoutingRule
    from vera_shared.timeutil import utc_naive_now

    class Rules:
        async def rules(self, task_type):
            return (RoutingRule("default", 5, ("opus",)),)

    class Directory:
        async def candidates(self, now):
            ready = utc_naive_now() + timedelta(seconds=30)
            return tuple(PickCandidate(eid, "opus", "ready", ready, "ok", "claude-code", 0, 2,
                                       projects)
                         for eid, projects in (("li_other", frozenset({"sim"})),
                                               ("li_vera", frozenset({"vera"}))))

    await _task(pg_db, "picked")
    async with pg_db() as s:
        before = (await s.execute(text(
            "SELECT status, lease_holder, lease_until, fencing_token, updated_at, "
            "pending_handoff_to FROM room_tasks WHERE task_id = 'picked'"))).one()
    router = PickRouter(room="main", rules=Rules(), directory=Directory())
    assert await shadow.shadow_pass(router) == 1
    async with pg_db() as s:
        after = (await s.execute(text(
            "SELECT status, lease_holder, lease_until, fencing_token, updated_at, "
            "pending_handoff_to FROM room_tasks WHERE task_id = 'picked'"))).one()
        rows = dict((await s.execute(text(
            "SELECT task_id, reason || ':' || executor_ids::text "
            "FROM office_dispatch_shadow"))).all())
        side = (await s.execute(text(
            "SELECT (SELECT count(*) FROM office_task_dispatch) + (SELECT count(*) FROM "
            "office_offers) + (SELECT count(*) FROM room_messages) + (SELECT count(*) FROM "
            "room_task_events)"))).scalar_one()
    assert rows == {"picked": 'picked:["li_vera"]'}
    assert tuple(after) == tuple(before) and side == 0
