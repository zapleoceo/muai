"""Адаптер порта Router к маршрутизации SOL A (`office/routing/policy.route`).

Условия Dot (room #8734, #8755): комната задаётся сервером при создании адаптера, main
неявно не берётся; задача без проекта или с неизвестным проектом не маршрутизируется;
пустой список допущенных исполнителей — «никому»; время из БД (UTC без tzinfo)
явно переводится в aware UTC, проверка route() не ослабляется. Совет триажа здесь не
применяется: его эпоха сверяется в TriageInbox (уникальный ключ room, task_id, offer_epoch)."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from vera_shared.office.ports.executor_directory import ExecutorDirectory
from vera_shared.office.ports.router import RouteContext, RouteOutcome
from vera_shared.office.ports.routing_policy import ExecutorPolicy, RulesSource
from vera_shared.office.routing.policy import ExecutorSnapshot, RoutingInput, route
from vera_shared.office.routing.project_key import project_key_or_none


def as_utc(at: datetime | None) -> datetime | None:
    """Наивное время БД — UTC (utc_naive_now); aware переводится в UTC."""
    if at is None:
        return None
    return at.replace(tzinfo=UTC) if at.utcoffset() is None else at.astimezone(UTC)


def _aware(view: ExecutorSnapshot) -> ExecutorSnapshot:
    return replace(view, ready_until=as_utc(view.ready_until),
                   paused_until=as_utc(view.paused_until),
                   projects_available=frozenset(
                       filter(None, map(project_key_or_none, view.projects_available))))


class SolRouter:
    """projects=None: список проектов не фиксируется, допуск решает политика (нет версии
    допуска — «никому»); задача без проекта всё равно unknown_project."""

    def __init__(self, *, room: str, projects: frozenset[str] | None, policy: ExecutorPolicy,
                 rules: RulesSource, directory: ExecutorDirectory) -> None:
        self._room = room
        self._projects = (None if projects is None
                          else frozenset(filter(None, map(project_key_or_none, projects))))
        self._policy, self._rules, self._directory = policy, rules, directory

    async def decide(self, ctx: RouteContext, now: datetime) -> RouteOutcome:
        if ctx.room != self._room:
            return RouteOutcome("untrusted_room")
        # ключ проекта — до всех проверок: явный список, политика и снимок сравнивают одно
        project = project_key_or_none(ctx.project)
        if project is None or (self._projects is not None and project not in self._projects):
            return RouteOutcome("unknown_project")
        grant = await self._policy.authorized(ctx.room, project)
        if not grant.executors:
            return RouteOutcome("none_authorized", policy_version=grant.version)
        # один момент aware UTC и для снимка каталога, и для route() (room #8767)
        at = as_utc(now)
        snapshots = tuple(_aware(v) for v in await self._directory.snapshots(at))
        task = RoutingInput(ctx.task_type, project, ctx.offer_epoch, grant.executors)
        try:
            decision = route(task, await self._rules.rules(ctx.task_type), snapshots, now=at)
        except ValueError:
            return RouteOutcome("routing_invalid", policy_version=grant.version)
        return RouteOutcome(decision.reason, decision.rule_version, decision.executor_ids,
                            grant.version)
