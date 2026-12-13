"""Порт Router: узкий стык диспетчера с маршрутизацией SOL A (`office/routing.route`).

Диспетчер не знает правил, пинов и триажа: он спрашивает Router и записывает ответ.
Адаптер над `route()` подключается, когда маршрутизация в master; до того —
`NoRouter`, и тень пишет reason=no_router."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

DEFAULT_TASK_TYPE = "default"


@dataclass(frozen=True)
class RouteContext:
    room: str
    task_id: str
    project: str | None
    task_type: str
    offer_epoch: int


@dataclass(frozen=True)
class RouteOutcome:
    reason: str
    rule_version: int | None = None
    executor_ids: tuple[str, ...] = ()
    policy_version: int | None = None


@runtime_checkable
class Router(Protocol):
    async def decide(self, ctx: RouteContext, now: datetime) -> RouteOutcome: ...


class NoRouter:
    async def decide(self, ctx: RouteContext, now: datetime) -> RouteOutcome:
        return RouteOutcome("no_router")
