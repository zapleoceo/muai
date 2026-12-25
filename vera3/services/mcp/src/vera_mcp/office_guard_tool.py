"""MCP-инструмент комнаты: исполнитель спрашивает ограничители перед внешним эффектом.

Ответ — рекомендация и запись в журнал «сработал бы»: пока у правила нет доверенного
адаптера, это добровольный вопрос и режим только observe (Dot #8687). Актор — агент
комнаты из токена. as_owner (сообщение от имени Димы) — только send_message и только от
принципалов OFFICE_OWNER_VOICE_PRINCIPALS: иначе любой агент выводил бы действие из-под правил.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared import flags
from vera_shared.office.policy.action import GuardAction, GuardFacts, InvalidAction
from vera_shared.office.policy.service import check_action

from vera_mcp.auth import client_of
from vera_mcp.room_common import _room

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,99}$")]


def owner_voice_principals() -> frozenset[str]:
    raw = flags.text("OFFICE_OWNER_VOICE_PRINCIPALS")
    return frozenset(p.strip() for p in raw.split(",") if p.strip())


async def office_guard_check(
    action: Annotated[str, Field(min_length=1, max_length=64)], ctx: Context,
    project: Name | None = None, branch: Name | None = None, force: bool | None = None,
    backup_age_s: Annotated[int | None, Field(ge=0)] = None,
    live_call: bool | None = None, live_send: bool | None = None,
    trust_class: Literal["owner", "agent", "service", "external"] | None = None,
    task_id: Annotated[str | None, Field(max_length=128)] = None,
    room: str = "main", as_owner: bool = False,
) -> dict[str, Any]:
    """Спросить ограничители ДО внешнего эффекта (deploy, git_push, branch_delete, db_delete, db_drop, file_delete, volume_delete, payment, secret_read, credential_change, send_message) с типизированными признаками действия. Сейчас все правила в observe: allowed=true, срабатывание пишется в журнал. Ask Office guards before a side effect."""
    actor = client_of(ctx)
    if as_owner and actor not in owner_voice_principals():
        raise PermissionError("as_owner is reserved for owner-voice principals")
    try:
        facts = GuardFacts.parse({k: v for k, v in {
            "project": project, "branch": branch, "force": force,
            "backup_age_s": backup_age_s, "live_call": live_call, "live_send": live_send,
            "trust_class": trust_class}.items() if v is not None})
        guard_action = GuardAction(kind=action, actor=actor,
                                   room=_room(room) if task_id else None, task_id=task_id,
                                   as_owner=as_owner, facts=facts)
    except InvalidAction as e:
        raise ValueError(f"invalid_request: {e}") from e
    decision = await check_action(guard_action)
    return {"allowed": decision.allowed, "blocked_by": list(decision.blocked_by),
            "hits": [{"guard_key": h.guard_key, "mode": h.mode, "reason": h.reason}
                     for h in decision.hits]}


GUARD_TOOLS = (office_guard_check,)
