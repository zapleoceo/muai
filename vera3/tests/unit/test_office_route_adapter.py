"""Адаптер Router → route() SOL A: проект и ACL от сервера, aware UTC, граница TTL."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from vera_shared.office.dispatch.route_adapter import SolRouter, as_utc
from vera_shared.office.ports.router import RouteContext, Router
from vera_shared.office.ports.routing_policy import (
    Authorization,
    DenyAllPolicy,
    ExecutorPolicy,
    NoRules,
    RulesSource,
)
from vera_shared.office.routing.policy import ExecutorSnapshot, RoutingRule

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 13, 3, 0, 0)  # как из БД: UTC без tzinfo
RULES = (RoutingRule("default", 1, ("primary", "secondary")),)


def view(executor_id: str, tier: str = "primary", ttl: timedelta = timedelta(seconds=30),
         **kw) -> ExecutorSnapshot:
    return ExecutorSnapshot(executor_id, tier, "ready", "ok", NOW + ttl,
                            frozenset(("Vera",)), 0, 1, **kw)


class Policy:
    def __init__(self, allowed: set[str]) -> None:
        self.allowed, self.asked = frozenset(allowed), []

    async def authorized(self, room, project):
        self.asked.append((room, project))
        return Authorization(self.allowed, 7)


class Rules:
    def __init__(self, rules=RULES) -> None:
        self._rules = rules

    async def rules(self, task_type):
        return tuple(r for r in self._rules if r.task_type == task_type)


class Directory:
    def __init__(self, *views) -> None:
        self.views, self.asked_at = views, []

    async def snapshots(self, now):
        self.asked_at.append(now)
        return self.views


def router(*views, allowed=("a", "b", "c"), rules=RULES, projects=("Vera",)) -> SolRouter:
    return SolRouter(room="main", projects=frozenset(projects), policy=Policy(set(allowed)),
                     rules=Rules(rules), directory=Directory(*views))


def ctx(project: str | None = "Vera", room: str = "main") -> RouteContext:
    return RouteContext(room, "t1", project, "default", 3)


async def test_valid_route_with_naive_db_times():
    out = await router(view("b", "secondary"), view("a"), view("x")).decide(ctx(), NOW)
    assert (out.reason, out.rule_version, out.executor_ids, out.policy_version) == (
        "ranked", 1, ("a", "b"), 7)


@pytest.mark.parametrize(("ttl", "ids"), [
    (timedelta(0), ()), (timedelta(microseconds=1), ("a",)), (-timedelta(seconds=1), ())])
async def test_ready_ttl_boundary(ttl, ids):
    out = await router(view("a", ttl=ttl)).decide(ctx(), NOW)
    assert out.executor_ids == ids
    assert out.reason == ("ranked" if ids else "none_eligible")


@pytest.mark.parametrize("project", [None, "Unknown"])
async def test_missing_or_unknown_project_is_never_routed(project):
    policy = Policy({"a"})
    r = SolRouter(room="main", projects=frozenset({"Vera"}), policy=policy, rules=Rules(),
                  directory=Directory(view("a")))
    assert (await r.decide(ctx(project), NOW)).reason == "unknown_project"
    assert policy.asked == []


async def test_empty_acl_means_nobody_not_everybody():
    assert (await router(view("a"), allowed=()).decide(ctx(), NOW)).reason == "none_authorized"
    assert (await router(view("a"), allowed=("b",)).decide(ctx(), NOW)).reason == "none_eligible"


async def test_room_is_bound_by_the_server():
    assert (await router(view("a")).decide(ctx(room="other"), NOW)).reason == "untrusted_room"


async def test_no_rule_and_ambiguous_rules_fail_closed():
    assert (await router(view("a"), rules=()).decide(ctx(), NOW)).reason == "no_rule"
    twice = (*RULES, RoutingRule("default", 1, ("secondary",)))
    assert (await router(view("a"), rules=twice).decide(ctx(), NOW)).reason == "routing_invalid"


async def test_paused_executor_compares_in_utc():
    paused = view("a", paused_until=NOW + timedelta(seconds=5))
    assert (await router(paused).decide(ctx(), NOW)).reason == "none_eligible"
    resumed = view("a", paused_until=NOW)
    assert (await router(resumed).decide(ctx(), NOW)).executor_ids == ("a",)


async def test_as_utc():
    assert as_utc(None) is None
    assert as_utc(NOW) == NOW.replace(tzinfo=UTC)
    plus3 = datetime(2026, 12, 13, 6, 0, tzinfo=timezone(timedelta(hours=3)))
    assert as_utc(plus3) == NOW.replace(tzinfo=UTC) and as_utc(plus3).tzinfo is UTC


async def test_stub_ports_grant_nothing():
    assert isinstance(DenyAllPolicy(), ExecutorPolicy) and isinstance(NoRules(), RulesSource)
    assert await DenyAllPolicy().authorized("main", "Vera") == Authorization(frozenset())
    assert await NoRules().rules("default") == ()
    assert isinstance(router(), Router)


async def test_directory_and_route_see_the_same_aware_utc_instant(monkeypatch):
    from vera_shared.office.dispatch import route_adapter

    seen = []
    real_route = route_adapter.route

    def spy(task, rules, snapshots, *, now, advice=None):
        seen.append(now)
        return real_route(task, rules, snapshots, now=now, advice=advice)

    monkeypatch.setattr(route_adapter, "route", spy)
    directory = Directory(view("a"))
    r = SolRouter(room="main", projects=frozenset({"Vera"}), policy=Policy({"a"}),
                  rules=Rules(), directory=directory)
    await r.decide(ctx(), NOW)
    (asked,) = directory.asked_at
    assert asked.tzinfo is UTC and asked == NOW.replace(tzinfo=UTC)
    assert seen == [asked] and seen[0] is asked
