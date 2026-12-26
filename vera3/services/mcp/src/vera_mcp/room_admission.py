"""Guard the public Room tool boundary before any work or history is returned.

Every protected tool runs here as its caller, so personal cards stay with Duet and DOT. The caller is read once
per call (`room_caller`): the checks here and the tool inside take its profile from there."""
from __future__ import annotations

from functools import wraps
from inspect import Parameter, signature
from typing import Any, get_type_hints

from mcp.server.mcpserver import Context
from vera_shared.room import privacy
from vera_shared.room.passport_poll import touch

from vera_mcp.auth import client_of
from vera_mcp.room_caller import calling_as, collect_caller
from vera_mcp.room_common import Instance, _room
from vera_mcp.room_enrollment import onboarding


def require_executor(tool):
    """Expose instance even for older read-only methods, preserving the MCP contract."""
    params = signature(tool)
    annotations = get_type_hints(tool, include_extras=True)
    added = {}
    for name, kind in (("ctx", Context), ("instance", Instance)):
        if name not in params.parameters:
            added[name] = Parameter(name, Parameter.KEYWORD_ONLY, annotation=kind, default=None)
            annotations[name] = kind

    @wraps(tool)
    async def checked(**kwargs: Any):
        actor, instance = client_of(kwargs["ctx"]), kwargs.get("instance")
        with calling_as(await collect_caller(actor, instance)) as caller:
            hint = await onboarding(actor, instance)
            if hint.get("required"):
                if tool.__name__ == "room_task_image":
                    raise ValueError(hint["required"])
                return {"ok": False, "agent": actor, **hint}
            await touch(actor, instance)
            with privacy.reading_as(caller.personal):
                if task_id := kwargs.get("task_id"):
                    await privacy.require_readable(_room(kwargs.get("room") or "main"), task_id)
                result = await tool(**{k: v for k, v in kwargs.items() if k not in added})
        return {**hint, **result} if hint and isinstance(result, dict) else result

    original = [p.replace(annotation=annotations.get(p.name, p.annotation)) for p in params.parameters.values()]
    checked.__signature__ = params.replace(parameters=[*original, *added.values()],
                                            return_annotation=annotations.get("return", params.return_annotation))
    checked.__annotations__ = annotations
    return checked
