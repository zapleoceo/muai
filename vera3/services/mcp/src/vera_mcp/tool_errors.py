"""Явные отказы контракта исполнителя — наружу фиксированным кодом и текстом.

mcp 2.x показывает клиенту текст только у ToolError, остальное — «Error executing tool X».
Так и должно остаться для неожиданных ошибок: их текст может прийти из зависимостей
(Dot, room #8862). Клиенту нужны лишь эти отказы, чтобы решить «новый экземпляр / повторный
hello / выход / офер упущен»; они уходят кодом из REFUSALS, а не текстом исключения."""
from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from vera_shared.office.ports.executor import NotAllowed, OfferLost
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.room.lease_instances import StaleInstance

P = ParamSpec("P")
R = TypeVar("R")


class ToolsDisabled(PermissionError):
    """Инструменты исполнителя не включены для принципала этого токена."""


REFUSALS: tuple[tuple[type[Exception], str], ...] = (
    (StaleInstance, "stale_instance: instance handle is stale; call room_instance_hello"),
    (HelloRequired, "hello_required: call office_hello first"),
    (ToolsDisabled, "tools_disabled: office executor tools are not enabled for this token"),
    (OfferLost, "offer_lost: the offer is no longer yours to accept"),
    (NotAllowed, "not_allowed: this executor may not take the task now"),
)
_KINDS = tuple(kind for kind, _ in REFUSALS)


def refusal_text(exc: Exception) -> str:
    return next(text for kind, text in REFUSALS if isinstance(exc, kind))


def contract_refusals(tool: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    @functools.wraps(tool)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await tool(*args, **kwargs)
        except _KINDS as exc:
            raise ToolError(refusal_text(exc)) from exc
    return wrapper
