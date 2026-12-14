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
from vera_shared.office.dispatch import live, shadow_repo, wiring
from vera_shared.office.dispatch.presence import PresenceDirectory, PresenceIndex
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
    monkeypatch.delenv(wiring.PRESENCE_ENV, raising=False)
    sample = wiring.presence_sample()
    assert sample is not None
    assert sample.config == "presence window=15m tiers=claude:primary,dot:primary"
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
async def test_nobody_in_the_room_is_none_eligible():
    await _world(claude_ago=None, dot_ago=None)
    sample = wiring.presence_sample()
    assert sample is not None
    outcome = await sample.router.decide(
        RouteContext("main", "t1", "Office", "default", 1), datetime.now(UTC))
    assert outcome.reason == "none_eligible"


async def test_presence_flag(monkeypatch):
    monkeypatch.setenv(wiring.PRESENCE_ENV, " OFF ")
    assert wiring.presence_sample() is None
    monkeypatch.setenv(wiring.PRESENCE_ENV, "bogus")
    assert wiring.presence_enabled() is False
    monkeypatch.setenv(wiring.PRESENCE_ENV, "on")
    assert wiring.presence_enabled() is True


@pytest.mark.usefixtures("sqlite_db")
async def test_help_tasks_are_not_routing_candidates():
    now = utc_naive_now()
    async with get_session() as s:
        for task_id in ("help-vc-1", "office-1", "helpdesk-1"):
            s.add(RoomTaskRow(room="main", task_id=task_id, created_by="vera", status="open",
                              fencing_token=0, paths=[], project="Office", created_at=now))
        await s.commit()
        found = await shadow_repo.candidates(s, room="main", since=now - timedelta(minutes=5),
                                             now=now, dispatcher_agent="vera", limit=10)
    assert sorted(c.task_id for c in found) == ["helpdesk-1", "office-1"]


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
