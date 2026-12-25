"""PickRouter — порт Router теневого и боевого диспетчера поверх agents.pick (O1).

Ответ Router тот же, что у SolRouter: причина, версия правила, упорядоченный список."""
from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import Protocol

from vera_shared.office.pick.rank import Pick, PickCandidate, current_rule, pick
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE, RouteContext, RouteOutcome
from vera_shared.office.ports.routing_policy import RulesSource
from vera_shared.office.routing.project_key import project_key_or_none


class PickDirectory(Protocol):
    async def candidates(self, now: datetime) -> tuple[PickCandidate, ...]: ...


class PickRouter:
    def __init__(self, *, room: str, rules: RulesSource, directory: PickDirectory) -> None:
        self._room, self._rules, self._directory = room, rules, directory

    def pass_scope(self) -> AbstractContextManager[None]:
        """Снимок каталога на проход диспетчера, если каталог его умеет (PgPickDirectory)."""
        scope = getattr(self._directory, "pass_scope", None)
        return scope() if scope is not None else nullcontext()

    async def choose(self, project: str | None, now: datetime, *,
                     task_type: str = DEFAULT_TASK_TYPE) -> Pick:
        # Room timestamps are naive UTC. Normalize before the directory reads leases and proofs.
        now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        key = project_key_or_none(project)
        rule = current_rule(await self._rules.rules(task_type), task_type)
        if key is None:
            return pick(None, (), rule, now=now)
        return pick(key, await self._directory.candidates(now), rule, now=now)

    async def decide(self, ctx: RouteContext, now: datetime) -> RouteOutcome:
        if ctx.room != self._room:
            return RouteOutcome("untrusted_room")
        try:
            result = await self.choose(ctx.project, now, task_type=ctx.task_type)
        except ValueError:
            return RouteOutcome("routing_invalid")
        return RouteOutcome(result.reason, result.rule_version, result.ranked)
