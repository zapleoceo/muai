"""Guard the public Room tool boundary before any work or history is returned."""
from __future__ import annotations

from functools import wraps
from inspect import Parameter, signature
from typing import Any, get_type_hints

from mcp.server.mcpserver import Context
from vera_shared.room.passport_poll import is_executor

from vera_mcp.auth import client_of
from vera_mcp.office_executor_tools import allowed_principals
from vera_mcp.room_common import Instance
from vera_mcp.room_enrollment import onboarding


def require_executor(tool):
    """Expose instance even for older read-only methods, preserving the MCP contract."""
    taking_work = tool.__name__ in {"room_task_next", "room_task_claim", "room_task_handoff_accept", "office_accept"}
    params = signature(tool)
    annotations = get_type_hints(tool, include_extras=True)
    added = {}
    for name, kind in (("ctx", Context), ("instance", Instance)):
        if name not in params.parameters:
            added[name] = Parameter(name, Parameter.KEYWORD_ONLY, annotation=kind, default=None)
            annotations[name] = kind

    @wraps(tool)
    async def checked(**kwargs: Any):
        actor = client_of(kwargs["ctx"])
        # Probe-only clients must receive the original office_accept access denial.
        eligible = tool.__name__ != "office_accept" or actor in allowed_principals()
        required = await onboarding(actor, kwargs.get("instance"),
                                    taking_work=taking_work and eligible and is_executor(actor))
        if required:
            if tool.__name__ == "room_task_image":
                raise ValueError(required["required"])
            return {"ok": False, "agent": actor, **required}
        return await tool(**{k: v for k, v in kwargs.items() if k not in added})

    original = [p.replace(annotation=annotations.get(p.name, p.annotation)) for p in params.parameters.values()]
    checked.__signature__ = params.replace(parameters=[*original, *added.values()],
                                            return_annotation=annotations.get("return", params.return_annotation))
    checked.__annotations__ = annotations
    return checked
