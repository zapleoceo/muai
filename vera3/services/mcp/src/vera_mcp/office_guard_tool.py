"""MCP-инструмент комнаты: исполнитель спрашивает ограничители перед внешним эффектом.

Актор — аутентифицированный агент комнаты, не параметр. as_owner (сообщение от имени Димы,
не ограничивается) принимается только от принципалов OFFICE_OWNER_VOICE_PRINCIPALS:
иначе любой агент обходил бы enforce одним флагом.
"""
from __future__ import annotations

import os
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office.policy.action import GuardAction
from vera_shared.office.policy.service import InvalidAction, check_action

from vera_mcp.auth import client_of
from vera_mcp.room_common import _room

Fact = str | int | float | bool | None


def owner_voice_principals() -> frozenset[str]:
    raw = os.environ.get("OFFICE_OWNER_VOICE_PRINCIPALS", "sim")
    return frozenset(p.strip() for p in raw.split(",") if p.strip())


async def office_guard_check(
    action: Annotated[str, Field(min_length=1, max_length=64)], ctx: Context,
    facts: dict[str, Fact] | None = None,
    task_id: Annotated[str | None, Field(max_length=128)] = None,
    room: str = "main", as_owner: bool = False,
) -> dict[str, Any]:
    """Спросить ограничители ДО внешнего эффекта (deploy, git_push, branch_delete, db_delete, db_drop, file_delete, volume_delete, payment, secret_read, credential_change, send_message). facts — признаки: project, branch, force, backup_age_s, live_call, live_send, trust_class. allowed=false — только при ограничителе в enforce; в observe срабатывание лишь пишется в журнал. Ask Office guards before a side effect."""
    actor = client_of(ctx)
    if as_owner and actor not in owner_voice_principals():
        raise PermissionError("as_owner is reserved for owner-voice principals")
    try:
        decision = await check_action(GuardAction(
            kind=action, actor=actor, room=_room(room) if task_id else None,
            task_id=task_id, as_owner=as_owner, facts=dict(facts or {})))
    except InvalidAction as e:
        raise ValueError(f"invalid_request: {e}") from e
    return {"allowed": decision.allowed, "blocked_by": list(decision.blocked_by),
            "hits": [{"guard_key": h.guard_key, "mode": h.mode, "reason": h.reason}
                     for h in decision.hits]}


GUARD_TOOLS = (office_guard_check,)
