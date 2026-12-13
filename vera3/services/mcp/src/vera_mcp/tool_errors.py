"""Ожидаемые отказы инструмента — наружу как ToolError, с текстом.

mcp 2.x показывает клиенту текст только у ToolError; любое другое исключение уходит как
«Error executing tool X» без причины. Клиенту исполнителя причина нужна, чтобы отличить
устаревший handle от выключенных инструментов (room #8855)."""
from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from vera_shared.room.task_errors import StaleLease

P = ParamSpec("P")
R = TypeVar("R")

#: отказы, текст которых написан для вызывающего агента и не несёт внутренностей
EXPECTED: tuple[type[Exception], ...] = (StaleLease, PermissionError, ValueError, LookupError)


def expected_errors(tool: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    @functools.wraps(tool)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await tool(*args, **kwargs)
        except EXPECTED as exc:
            raise ToolError(str(exc)) from exc
    return wrapper
