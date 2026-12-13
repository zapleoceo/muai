"""Явные отказы контракта исполнителя — наружу фиксированным кодом и текстом.

mcp 2.x показывает клиенту текст только у ToolError, остальное — «Error executing tool X».
Так и должно остаться для неожиданных ошибок: их текст может прийти из зависимостей
(Dot, room #8862). Клиенту нужны лишь эти отказы, чтобы решить «новый экземпляр / повторный
hello / выход / офер упущен»; они уходят кодом из REFUSALS, а не текстом исключения."""
from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar, get_args

from mcp.server.mcpserver.exceptions import ToolError
from vera_shared.office.ports.executor import NotAllowed, OfferLost
from vera_shared.office.registry.access_contract import (
    AttestationRejected,
    RejectReason,
)
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.room.lease_instances import StaleInstance

P = ParamSpec("P")
R = TypeVar("R")


class ToolsDisabled(PermissionError):
    """Инструменты исполнителя не включены для принципала этого токена."""


class AccessToolsDisabled(ToolsDisabled):
    """Инструменты проб доступа к проекту (OFFICE_ACCESS_TOOLS) не включены для токена."""


REFUSALS: tuple[tuple[type[Exception], str], ...] = (
    (StaleInstance, "stale_instance: instance handle is stale; call room_instance_hello"),
    (HelloRequired, "hello_required: call office_hello first"),
    (ToolsDisabled, "tools_disabled: office executor tools are not enabled for this token"),
    (OfferLost, "offer_lost: the offer is no longer yours to accept"),
    (NotAllowed, "not_allowed: this executor may not take the task now"),
)
ACCESS_DISABLED = "tools_disabled: office access tools are not enabled for this token"
#: отказ пробы доступа к проекту — фиксированный код на каждую причину контракта
ACCESS_REFUSALS: dict[str, str] = {
    reason: f"access_rejected:{reason}" for reason in get_args(RejectReason)}
_KINDS = (*(kind for kind, _ in REFUSALS), AttestationRejected)


def refusal_text(exc: Exception) -> str:
    if isinstance(exc, AttestationRejected):
        return ACCESS_REFUSALS.get(str(exc.reason), "access_rejected:unknown")
    if isinstance(exc, AccessToolsDisabled):
        return ACCESS_DISABLED
    return next(text for kind, text in REFUSALS if isinstance(exc, kind))


def contract_refusals(tool: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    @functools.wraps(tool)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await tool(*args, **kwargs)
        except _KINDS as exc:
            raise ToolError(refusal_text(exc)) from exc
    return wrapper
