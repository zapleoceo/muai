"""Допуск к коротким инструментам: проверки прежние, отказ короткий и называет новое имя."""
from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from vera_shared.room.lease_instances import instance_profile

from vera_mcp import office_rules
from vera_mcp.auth import client_of
from vera_mcp.room_admission import require_executor
from vera_mcp.tool_errors import room_refusals
from vera_mcp.tool_names import new_names

Tool = Callable[..., Awaitable[Any]]
NOT_REGISTERED = "Сначала войди через hello и передавай выданный instance."
RULES_CHANGED = "Правила обновились. Прочти их и повтори вызов."
_RULES_KEYS = frozenset({"rules_outdated", "rules_version", "rules_hint", "rules"})


def short_refusals(tool: Tool) -> Tool:
    @functools.wraps(tool)
    async def renamed(*args: Any, **kwargs: Any) -> Any:
        try:
            return await tool(*args, **kwargs)
        except ToolError as exc:
            raise ToolError(new_names(str(exc))) from exc
    return renamed


async def mark_rules_read(principal: str, instance: str) -> None:
    """Отметка ставится вместе с текстом правил в этом же ответе, отдельного подтверждения нет."""
    await instance_profile(principal, instance, acknowledgement=(office_rules.VERSION, office_rules.DIGEST))


def short_tool(tool: Tool) -> Tool:
    checked = room_refusals(require_executor(tool))

    @functools.wraps(checked)
    async def answered(**kwargs: Any) -> Any:
        result = await checked(**kwargs)
        if not isinstance(result, dict):
            return result
        required = result.get("required")
        if required == "room_executor_register":
            return {"ok": False, "reason": NOT_REGISTERED, "next": "hello"}
        if not result.get("rules_outdated"):
            return result
        await mark_rules_read(client_of(kwargs["ctx"]), kwargs["instance"])
        rules = {"rules": office_rules.TEXT}
        if required:
            return {"ok": False, "reason": RULES_CHANGED, "next": tool.__name__, **rules}
        return {**{key: value for key, value in result.items() if key not in _RULES_KEYS}, **rules}
    return short_refusals(answered)
