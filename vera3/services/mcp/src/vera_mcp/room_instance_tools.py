"""MCP-регистрация экземпляра держателя аренды (Офис v2, E0).

Один токен — один principal, но экземпляров под ним может быть несколько (ноутбуки,
табы, переподключения). instance выдаёт сервер; clientInfo и label — лишь подпись."""
from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.room.lease_instances import register_instance

from vera_mcp.auth import client_of
from vera_mcp.room_common import Instance
from vera_mcp.room_enrollment import room_executor_register, room_rules_ack
from vera_mcp.tool_errors import contract_refusals


async def room_instance_hello(
    ctx: Context, label: Annotated[str | None, Field(max_length=128)] = None,
    resume: Instance = None,
) -> dict[str, Any]:
    """Получить instance — handle экземпляра для аренды. Передавай его как instance= в claim/next/update/progress/release/state/wait/ask/handoff, вместе с fencing_token. После переподключения вызови снова с resume=<последний handle>: эпоха вырастет, старый handle и старые fencing перестанут действовать, повторный claim перенесёт аренду. Register this client instance for task leases."""
    issued = await register_instance(principal=client_of(ctx), label=label, resume=resume)
    return {"ok": True, **issued}


INSTANCE_TOOLS = tuple(contract_refusals(fn) for fn in (room_instance_hello, room_executor_register, room_rules_ack))
