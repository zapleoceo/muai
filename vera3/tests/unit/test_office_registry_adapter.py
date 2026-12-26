"""Адаптер реестра SOL B (миграция 075): hello → проба → ready, повторы, resume, снимок.

Проба доказывает только живость: проекты в снимок попадают лишь через ProjectAccess
(room #8791). Повтор того же ответа — сохранённый исход без продления; утерянный
challenge — замена пробы после паузы, с лимитом на эпоху."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.dispatch.wiring import shadow_router
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.registry import enrollment, probing
from vera_shared.office.registry.directory import PgExecutorDirectory, PgExecutorIndex
from vera_shared.office.registry.tiers import UNRANKED, parse_tiers
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room.lease_check import StaleInstance
from vera_shared.room.lease_instances import register_instance

pytestmark = pytest.mark.asyncio
CLAIM = enrollment.HelloClaim("claude-code", "acer", None, ("Vera", "SIM"), 2)


@pytest.fixture(autouse=True)
def _tiers(monkeypatch):
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setattr(probing, "PROBE_RETRY_PAUSE", timedelta(0))


class Access:
    async def proven(self, epochs, now):
        return dict.fromkeys(epochs, frozenset({"Vera"}))


async def _enrolled(principal: str = "claude") -> tuple[str, str]:
    issued = await register_instance(principal=principal)
    await enrollment.office_hello(principal, issued["instance"], CLAIM)
    return issued["instance_id"], issued["instance"]


async def _ready(principal: str = "claude") -> tuple[str, str]:
    executor_id, handle = await _enrolled(principal)
    probe = (await probing.office_wait(principal, handle))["probes"][0]
    reply = await probing.office_probe_result(principal, handle, probe["probe_id"],
                                              probe["challenge"])
    assert reply.verdict.passed and reply.verdict.status == "ready"
    return executor_id, handle


async def _events(get_session, kind: str) -> int:
    from vera_shared.db.models_office_registry import OfficeExecutorEventRow as E
    async with get_session() as s:
        return (await s.execute(select(func.count()).where(E.kind == kind))).scalar_one()


async def test_hello_needs_a_handle_and_enrolls_with_server_tier(sqlite_db) -> None:
    with pytest.raises(ValueError, match="instance handle"):
        await enrollment.office_hello("claude", None, CLAIM)  # type: ignore[arg-type]
    issued = await register_instance(principal="claude")
    out = await enrollment.office_hello("claude", issued["instance"], CLAIM)
    assert (out["status"], out["tier"], out["projects_verified"]) == ("enrolling", "primary", [])
    with pytest.raises(StaleInstance):
        await enrollment.office_hello("codex", issued["instance"], CLAIM)
    codex = await register_instance(principal="codex")
    assert (await enrollment.office_hello("codex", codex["instance"], CLAIM))["tier"] == UNRANKED


async def test_probe_makes_ready_and_a_replayed_answer_returns_the_stored_outcome(sqlite_db) -> None:
    executor_id, handle = await _enrolled()
    first = await probing.office_wait("claude", handle)
    probe = first["probes"][0]
    assert first["status"] == "enrolling" and first["offers"] == []
    first_reply = await probing.office_probe_result("claude", handle, probe["probe_id"],
                                                    probe["challenge"])
    granted = first_reply.verdict.ready_until
    assert first_reply.verdict.passed and first_reply.current_ready_until == granted
    replay = await probing.office_probe_result("claude", handle, probe["probe_id"],
                                               probe["challenge"])
    assert replay == first_reply
    assert await _events(sqlite_db, "probe_passed") == 1
    again = await probing.office_wait("claude", handle)
    assert again["status"] == "ready" and again["probes"] == []
    extended = datetime.fromisoformat(again["ready_until"])
    assert extended > granted
    # успешная проба → wait → повтор: исход пробы прежний, текущая готовность — новая (#8796)
    later = await probing.office_probe_result("claude", handle, probe["probe_id"],
                                              probe["challenge"])
    assert later.verdict == first_reply.verdict
    assert (later.current_status, later.current_ready_until) == ("ready", extended)
    assert await _events(sqlite_db, "probe_passed") == 1


async def test_replay_after_the_window_closed_reports_current_not_ready(sqlite_db,
                                                                        monkeypatch) -> None:
    _, handle = await _enrolled()
    probe = (await probing.office_wait("claude", handle))["probes"][0]
    first = await probing.office_probe_result("claude", handle, probe["probe_id"],
                                              probe["challenge"])
    real_now = probing.datetime.now

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return real_now(tz) + timedelta(hours=1)

    monkeypatch.setattr(probing, "datetime", Later)
    replay = await probing.office_probe_result("claude", handle, probe["probe_id"],
                                               probe["challenge"])
    assert replay.verdict == first.verdict
    assert (replay.current_status, replay.current_ready_until) == ("offline", None)


async def test_wrong_answer_fails_and_a_lost_challenge_is_replaced(sqlite_db) -> None:
    _, handle = await _enrolled()
    old = (await probing.office_wait("claude", handle))["probes"][0]
    replaced = (await probing.office_wait("claude", handle))["probes"][0]
    assert replaced["probe_id"] != old["probe_id"]
    stale = await probing.office_probe_result("claude", handle, old["probe_id"], old["challenge"])
    assert not stale.verdict.passed and stale.verdict.status == "enrolling"
    wrong = await probing.office_probe_result("claude", handle, replaced["probe_id"], "nope")
    assert not wrong.verdict.passed
    with pytest.raises(ValueError, match="unknown probe"):
        await probing.office_probe_result("claude", handle, "pr_missing", "x")


async def test_probes_per_epoch_are_limited_and_paused(sqlite_db, monkeypatch) -> None:
    _, handle = await _enrolled()
    issued = [(await probing.office_wait("claude", handle))["probes"]
              for _ in range(probing.MAX_PROBES_PER_EPOCH + 2)]
    assert sum(len(p) for p in issued) == probing.MAX_PROBES_PER_EPOCH
    monkeypatch.setattr(probing, "PROBE_RETRY_PAUSE", timedelta(hours=1))
    _, other = await _enrolled()
    assert len((await probing.office_wait("claude", other))["probes"]) == 1
    assert (await probing.office_wait("claude", other))["probes"] == []


async def test_resume_invalidates_readiness_until_a_new_probe(sqlite_db) -> None:
    executor_id, handle = await _ready()
    assert await PgExecutorIndex().executors_of(frozenset({"claude"})) == {executor_id}
    resumed = await register_instance(principal="claude", resume=handle)
    assert await PgExecutorIndex().executors_of(frozenset({"claude"})) == frozenset()
    with pytest.raises(StaleInstance):
        await probing.office_wait("claude", handle)
    out = await enrollment.office_hello("claude", resumed["instance"], CLAIM)
    assert (out["status"], out["epoch"]) == ("enrolling", resumed["epoch"])
    assert await _events(sqlite_db, "reconnect") == 1


async def test_self_report_cannot_claim_ready(sqlite_db) -> None:
    _, handle = await _ready()
    assert await enrollment.office_state("claude", handle, "busy", "low", None) == "busy"
    with pytest.raises(NotAllowed):
        await enrollment.office_state("claude", handle, "ready", "ok", None)  # type: ignore[arg-type]


async def test_snapshot_has_no_projects_without_a_trusted_access_check(sqlite_db) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    executor_id, _ = await _ready()
    now = datetime.now(UTC)
    async with sqlite_db() as s:
        s.add(RoomTaskRow(room="main", task_id="held", created_by="dot", status="in_progress",
                          fencing_token=1, paths=[], holder_instance=executor_id,
                          lease_holder="claude",
                          lease_until=now.replace(tzinfo=None) + timedelta(minutes=5)))
        await s.commit()
    (view,) = await PgExecutorDirectory().snapshots(now)
    assert (view.status, view.tier, view.projects_available, view.active_leases,
            view.max_parallel) == ("ready", "primary", frozenset(), 1, 2)
    (trusted,) = await PgExecutorDirectory(Access()).snapshots(now)
    assert trusted.projects_available == {"Vera"}


async def test_shadow_router_ranks_only_with_grant_rule_and_verified_access(sqlite_db) -> None:
    from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
    executor_id, _ = await _ready()
    await set_project_grants(room="main", project="Vera", principals=["claude"],
                             changed_by="dima", reason="тест")
    async with sqlite_db() as s:
        s.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                   conditions={}, active=True, changed_by="dima", reason="r"))
        await s.commit()
    ctx = RouteContext("main", "t-1", "Vera", "default", 1)
    now = datetime.now(UTC)
    assert (await shadow_router().decide(ctx, now)).reason == "none_eligible"
    ranked = await shadow_router(directory=PgExecutorDirectory(Access())).decide(ctx, now)
    assert (ranked.reason, ranked.executor_ids, ranked.policy_version) == (
        "ranked", (executor_id,), 1)


@pytest.mark.parametrize("raw", ["claude", "claude:", "Claude:primary", "claude:unranked",
                                 "claude:a,claude:b"])
async def test_tier_config_rejects_bad_entries(raw) -> None:
    with pytest.raises(ValueError, match="OFFICE_EXECUTOR_TIERS"):
        parse_tiers(raw)
