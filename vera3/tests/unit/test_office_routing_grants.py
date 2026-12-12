"""Серверная политика допусков проектов и правила маршрутизации (миграция 074).

Допуск — только дописыванием версии; пустой или битый — «никому»; принципалы в
executor_id переводит реестр (ExecutorIndex), без него — никому. SolRouter в тени
получает честные none_authorized / no_rule / none_eligible."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from vera_shared.db import models_office_routing  # noqa: F401 — таблицы для sqlite_db
from vera_shared.office.dispatch.route_adapter import SolRouter
from vera_shared.office.dispatch.wiring import shadow_router
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.ports.routing_policy import Authorization, NoExecutors
from vera_shared.office.routing import grants_cli
from vera_shared.office.routing.grants_service import (
    project_grant_history,
    set_project_grants,
)
from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource, rule_of
from vera_shared.office.routing.policy import ExecutorSnapshot
from vera_shared.office.routing.project_key import (
    BadProjectKey,
    project_key,
    project_key_or_none,
)

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)


class Index:
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping, self.asked = mapping, []

    async def executors_of(self, principals: frozenset[str]) -> frozenset[str]:
        self.asked.append(principals)
        return frozenset(e for p, e in self.mapping.items() if p in principals)


class Directory:
    def __init__(self, *views: ExecutorSnapshot) -> None:
        self.views = views

    async def snapshots(self, now: datetime) -> tuple[ExecutorSnapshot, ...]:
        return self.views


def _ready(executor_id: str, tier: str = "primary") -> ExecutorSnapshot:
    return ExecutorSnapshot(executor_id, tier, "ready", "ok", datetime(2026, 12, 13, 11, 0),
                            frozenset({"Vera"}), 0, 1)


def _ctx(project: str | None = "Vera") -> RouteContext:
    return RouteContext("main", "t-1", project, "default", 1)


async def _grant(principals: list[str], reason: str = "тест") -> int:
    return await set_project_grants(room="main", project="Vera", principals=principals,
                                    changed_by="dima", reason=reason)


async def _rule(get_session, version: int, candidates, *, active: bool = True) -> None:
    from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
    async with get_session() as s:
        s.add(OfficeRoutingRuleRow(version=version, task_type="default", candidates=candidates,
                                   conditions={}, active=active, changed_by="dima", reason="r"))
        await s.commit()


async def test_grants_are_appended_as_versions_and_history_is_kept(sqlite_db) -> None:
    assert await _grant(["codex", "claude", "claude"], "старт") == 1
    assert await _grant([], "закрыли") == 2
    history = await project_grant_history("main", "Vera")
    assert [(g.version, g.principals, g.reason) for g in history] == [
        (1, ("claude", "codex"), "старт"), (2, (), "закрыли")]


@pytest.mark.parametrize(("kwargs", "error"), [
    ({"room": "Main"}, "bad room"),
    ({"project": "bad project"}, "bad project"),
    ({"principals": ["Claude"]}, "bad principal"),
    ({"changed_by": " "}, "changed_by"),
    ({"reason": ""}, "reason"),
])
async def test_grant_input_is_validated(sqlite_db, kwargs, error) -> None:
    args = {"room": "main", "project": "Vera", "principals": ["claude"],
            "changed_by": "dima", "reason": "r"} | kwargs
    with pytest.raises(ValueError, match=error):
        await set_project_grants(**args)


async def test_policy_maps_current_principals_through_the_registry(sqlite_db) -> None:
    index = Index({"claude": "li_c", "codex": "li_x", "dot": "li_d"})
    policy = GrantPolicy(index)
    assert await policy.authorized("main", "Vera") == Authorization(frozenset(), None)
    assert index.asked == []
    await _grant(["claude", "dot"])
    assert await policy.authorized("main", "Vera") == Authorization(
        frozenset({"li_c", "li_d"}), 1)
    await _grant(["codex"])
    assert await policy.authorized("main", "Vera") == Authorization(frozenset({"li_x"}), 2)
    await _grant([])
    assert await policy.authorized("main", "Vera") == Authorization(frozenset(), 3)
    assert await GrantPolicy(NoExecutors()).authorized("main", "Vera") == Authorization(
        frozenset(), 3)


@pytest.mark.parametrize(("written", "asked"), [
    ("Vera", "vera"), ("vera", "Vera"), (" SIM ", "sim"), ("sim", "SIM"),
])
async def test_project_names_compare_by_one_canonical_key(sqlite_db, written, asked) -> None:
    await set_project_grants(room="main", project=written, principals=["claude"],
                             changed_by="dima", reason="r")
    assert await set_project_grants(room="main", project=asked, principals=["claude", "dot"],
                                    changed_by="dima", reason="r") == 2
    policy = GrantPolicy(Index({"claude": "li_c", "dot": "li_d"}))
    for name in (written, asked, written.upper()):
        assert await policy.authorized("main", name) == Authorization(
            frozenset({"li_c", "li_d"}), 2)
    assert len(await project_grant_history("main", asked)) == 2
    ctx = RouteContext("main", "t-1", asked, "default", 1)
    assert (await shadow_router(executors=Index({"claude": "li_c"})).decide(
        ctx, NOW)).reason == "no_rule"


@pytest.mark.parametrize("name", ["", "   ", "проект", "a b", "-vera", "x" * 65, "ИИ-звонилка",
                                  "\u212aera", "\u017fim", "ve\u0131ra"])
async def test_project_key_is_non_empty_ascii(sqlite_db, name) -> None:
    with pytest.raises(BadProjectKey):
        project_key(name)
    assert project_key_or_none(name) is None
    with pytest.raises(ValueError, match="bad project"):
        await set_project_grants(room="main", project=name, principals=["claude"],
                                 changed_by="dima", reason="r")


async def test_explicit_project_list_compares_canonical_keys(sqlite_db) -> None:
    await _grant(["claude"])
    router = SolRouter(room="main", projects=frozenset({"Vera", "bad name"}),
                       policy=GrantPolicy(Index({"claude": "li_c"})), rules=PgRulesSource(),
                       directory=Directory())
    assert (await router.decide(_ctx("vera"), NOW)).reason == "no_rule"
    assert (await router.decide(_ctx(" VERA "), NOW)).reason == "no_rule"
    for other in ("Sim", "bad name", "проект", ""):
        assert (await router.decide(_ctx(other), NOW)).reason == "unknown_project"


async def test_broken_grant_row_means_nobody(sqlite_db) -> None:
    from vera_shared.db.models_office_routing import OfficeProjectGrantRow
    async with sqlite_db() as s:
        s.add(OfficeProjectGrantRow(room="main", project="vera", version=1,
                                    principals={"claude": True}, changed_by="x", reason="r"))
        await s.commit()
    assert await GrantPolicy(Index({"claude": "li_c"})).authorized("main", "Vera") == Authorization(
        frozenset(), 1)


async def test_rules_source_returns_active_rules_as_tiers(sqlite_db) -> None:
    await _rule(sqlite_db, 1, ["primary"], active=False)
    await _rule(sqlite_db, 2, ["primary", "review"])
    rules = await PgRulesSource().rules("default")
    assert [(r.version, r.tiers) for r in rules] == [(2, ("primary", "review"))]
    assert await PgRulesSource().rules("other") == ()


@pytest.mark.parametrize("candidates", [[], {"tier": "primary"}, ["primary", ""], [1]])
async def test_malformed_rule_candidates_are_a_configuration_error(candidates) -> None:
    with pytest.raises(ValueError, match="candidates must list tiers"):
        rule_of("default", 3, candidates)


async def test_shadow_router_fails_closed_until_grants_rules_and_executors(sqlite_db) -> None:
    assert (await shadow_router().decide(_ctx(None), NOW)).reason == "unknown_project"
    assert (await shadow_router().decide(_ctx(), NOW)).reason == "none_authorized"
    await _grant(["claude"])
    assert (await shadow_router().decide(_ctx(), NOW)).reason == "none_authorized"
    index = Index({"claude": "li_c"})
    assert (await shadow_router(executors=index).decide(_ctx(), NOW)).reason == "no_rule"
    await _rule(sqlite_db, 1, ["primary"])
    assert (await shadow_router(executors=index).decide(_ctx(), NOW)).reason == "none_eligible"
    ranked = await shadow_router(executors=index, directory=Directory(
        _ready("li_c"), _ready("li_x"))).decide(_ctx(), NOW)
    assert (ranked.reason, ranked.rule_version, ranked.executor_ids, ranked.policy_version) == (
        "ranked", 1, ("li_c",), 1)
    shouted = await shadow_router(executors=index, directory=Directory(_ready("li_c"))).decide(
        RouteContext("main", "t-2", " VERA ", "default", 1), NOW)
    assert (shouted.reason, shouted.executor_ids) == ("ranked", ("li_c",))


async def test_cli_sets_and_shows_grant_versions(sqlite_db, capsys) -> None:
    await grants_cli._run(grants_cli._parser().parse_args(
        ["set", "--project", "Vera", "--principals", "claude, codex", "--by", "dima",
         "--reason", "старт тени"]))
    await grants_cli._run(grants_cli._parser().parse_args(["show", "--project", "Vera"]))
    out = capsys.readouterr().out
    assert "main/Vera v1: claude, codex" in out
    assert "dima: claude, codex (старт тени)" in out
