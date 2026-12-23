"""O1: agents.pick v2 — фильтр T1 §6.3 (доступ, жив, лимит, слот) и порядок качество →
цена → загрузка; исполнитель с неизвестным доступом просто не получает предложение."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_registry,
    models_room_lease,
)
from vera_shared.office.dispatch.wiring import pick_router
from vera_shared.office.pick.directory import PgPickDirectory
from vera_shared.office.pick.rank import (
    PickCandidate,
    current_rule,
    limits_exhausted,
    pick,
)
from vera_shared.office.pick.router import PickRouter, pick_executor
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.routing.policy import RoutingRule

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
RULE = RoutingRule("default", 3, ("opus", "sonnet"))


def cand(executor_id: str, **kw) -> PickCandidate:
    base = {"executor_id": executor_id, "tier": "opus", "status": "ready",
                "ready_until": NOW + timedelta(minutes=5), "quota_state": "ok", "runtime": "claude-code",
                "active_leases": 0, "max_parallel": 2, "projects": frozenset({"vera"})}
    return PickCandidate(**{**base, **kw})


def test_unknown_access_gets_no_offer():
    assert pick("vera", [cand("a", projects=frozenset())], RULE, now=NOW).reason == "no_access"
    assert pick(None, [cand("a")], RULE, now=NOW).reason == "no_project"


@pytest.mark.parametrize("change", [
    {"status": "enrolling"}, {"status": "offline"}, {"ready_until": None},
    {"ready_until": NOW - timedelta(seconds=1)}, {"paused_until": NOW + timedelta(minutes=1)},
    {"quota_state": "exhausted"}, {"active_leases": 2},
    {"limits": ({"window": "5h", "percent_used": 100, "resets_at": "2026-12-19T13:00:00Z"},)},
])
def test_not_free_is_filtered(change):
    result = pick("vera", [cand("a", **change)], RULE, now=NOW)
    assert (result.reason, result.executor_id) == ("none_free", None)


def test_busy_with_free_slot_and_past_pause_still_counts():
    c = cand("a", status="busy", active_leases=1, paused_until=NOW - timedelta(minutes=1))
    assert pick("vera", [c], RULE, now=NOW).executor_id == "a"


def test_limits_reset_in_the_past_or_below_full_do_not_block():
    windows = [{"percent_used": 100, "resets_at": "2026-12-19T11:00:00+00:00"},
               {"percent_used": 99.5}, {"percent_used": "full"}, "garbage"]
    assert not limits_exhausted("ok", windows, NOW)
    assert limits_exhausted("ok", [{"percent_used": 100, "resets_at": "bad"}], NOW)
    assert limits_exhausted("ok", [{"percent_used": 120,
                                    "resets_at": datetime(2026, 12, 19, 13)}], NOW)


def test_rank_quality_then_price_then_load():
    picked = pick("vera", [
        cand("load", active_leases=1),
        cand("paid", runtime="aibroker-claude"),
        cand("sonnet", tier="sonnet"),
        cand("unranked", tier="unranked"),
        cand("best"),
    ], RULE, now=NOW)
    assert picked.ranked == ("best", "load", "paid", "sonnet", "unranked")
    assert (picked.reason, picked.rule_version, picked.executor_id) == ("picked", 3, "best")


def test_no_rule_keeps_everyone_and_exclude_skips_the_holder():
    picked = pick("vera", [cand("a", tier="x"), cand("b", tier="y")], None, now=NOW,
                  exclude=frozenset({"a"}))
    assert picked.ranked == ("b",) and picked.rule_version is None


def test_current_rule_takes_latest_active_version():
    rules = [RoutingRule("default", 1, ("a",)), RoutingRule("default", 4, ("b",), active=False),
             RoutingRule("default", 2, ("c",)), RoutingRule("other", 9, ("d",))]
    assert current_rule(rules, "default").version == 2
    assert current_rule(rules, "none") is None


class Rules:
    def __init__(self, rules=(RULE,), fail: bool = False) -> None:
        self._rules, self._fail = rules, fail

    async def rules(self, task_type):
        if self._fail:
            raise ValueError("bad rule")
        return self._rules


class Directory:
    def __init__(self, *items: PickCandidate) -> None:
        self.items = items

    async def candidates(self, now):
        return self.items


@pytest.mark.asyncio
async def test_router_answers_like_the_router_port():
    router = PickRouter(room="main", rules=Rules(), directory=Directory(cand("a"), cand("b")))
    ctx = RouteContext("main", "t", "Vera", "default", 1)
    outcome = await router.decide(ctx, NOW)
    assert (outcome.reason, outcome.rule_version, outcome.executor_ids) == ("picked", 3, ("a", "b"))
    assert (await router.decide(replace(ctx, room="side"), NOW)).reason == "untrusted_room"
    assert (await router.decide(replace(ctx, project=None), NOW)).reason == "no_project"
    broken = PickRouter(room="main", rules=Rules(fail=True), directory=Directory())
    assert (await broken.decide(ctx, NOW)).reason == "routing_invalid"
    assert await pick_executor(router, "Vera", NOW, exclude=frozenset({"a"})) == "b"


class Access:
    async def verified(self, executor_id, epoch, now, *, session=None):
        return frozenset({"Vera"}) if executor_id == "li_ok" else frozenset()


@pytest.mark.asyncio
async def test_directory_reads_registry_with_proven_access_only(sqlite_db, monkeypatch):
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:opus")
    ready = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)
    async with sqlite_db() as s:
        for iid in ("li_ok", "li_none"):
            s.add(RoomLeaseInstanceRow(instance_id=iid, principal="claude", secret_sha256="0" * 64))
            await s.flush()
            s.add(OfficeExecutorRow(executor_id=iid, principal="claude", runtime="claude-code",
                                    machine="acer", status="ready", ready_until=ready,
                                    max_parallel=2, limits=[{"percent_used": 10}, "junk"]))
    items = await PgPickDirectory("main", Access()).candidates(datetime.now(UTC))
    by_id = {c.executor_id: c for c in items}
    assert by_id["li_ok"].projects == frozenset({"vera"}) and by_id["li_none"].projects == frozenset()
    assert by_id["li_ok"].tier == "opus" and by_id["li_ok"].limits == ({"percent_used": 10},)
    router = PickRouter(room="main", rules=Rules(), directory=PgPickDirectory("main", Access()))
    assert await pick_executor(router, "Vera", datetime.now(UTC)) == "li_ok"


def test_pick_router_wiring_builds():
    assert isinstance(pick_router(), PickRouter)


def test_pick_never_offers_outside_proven_access():
    """Перебор сочетаний: в ranked только исполнители с доказанным доступом к проекту задачи."""
    import itertools
    projects = (frozenset(), frozenset({"vera"}), frozenset({"sim"}), frozenset({"vera", "sim"}))
    tiers, runtimes = ("opus", "unranked"), ("claude-code", "aibroker-codex")
    pool = [cand(f"e{i}", projects=p, tier=t, runtime=r, active_leases=i % 2)
            for i, (p, t, r) in enumerate(itertools.product(projects, tiers, runtimes))]
    for size in (1, 2, 3):
        for group in itertools.combinations(pool, size):
            for project in ("vera", "sim", "other"):
                for rule in (RULE, None):
                    ranked = pick(project, group, rule, now=NOW).ranked
                    allowed = {c.executor_id for c in group if project in c.projects}
                    assert set(ranked) <= allowed
