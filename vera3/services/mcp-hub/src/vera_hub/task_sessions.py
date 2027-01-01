"""Server-assigned Hub tools for a single Office lease."""
from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from vera_shared import flags
from vera_shared.crypto import is_encrypted
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.hub.names import split_tool_name, tool_allowed
from vera_shared.hub.secrets import HubKeyMissing, seal, token_hash, unseal
from vera_shared.timeutil import utc_naive_now

from vera_hub.auth import AgentCtx
from vera_hub.calls import record_call
from vera_hub.catalog import Catalog
from vera_hub.meta import tool_result
from vera_hub.rpc_messages import error, success

REGISTER = "hub_register_session"
REGISTER_TOOL = {
    "name": REGISTER,
    "description": "Register with a ticket. With session_key, list assigned tools or call tool with arguments.",
    "inputSchema": {"type": "object", "properties": {"ticket": {"type": "string"},
                    "session_key": {"type": "string"}, "tool": {"type": "string"},
                    "arguments": {"type": "object"}},
                    "oneOf": [{"required": ["ticket"]}, {"required": ["session_key"]}], "additionalProperties": False},
}


@dataclass(frozen=True)
class Scope:
    actor: AgentCtx
    tools: frozenset[str]


async def assignment(account: AgentCtx, digest: str) -> Scope | None:
    policy = json.loads(flags.text("HUB_TASK_ASSIGNMENTS") or "{}")
    grant = policy.get(digest) if isinstance(policy, dict) else None
    if not grant or grant["account"] != account.name:
        return None
    async with get_session() as db:
        task = await db.get(RoomTaskRow, (grant["room"], grant["task"]))
        if (task is None or task.status != "in_progress" or task.lease_until is None
                or task.lease_until <= utc_naive_now() or task.project != grant["project"]
                or task.fencing_token != grant["fence"] or task.lease_holder != grant["role"]):
            return None
        row = await db.scalar(select(HubAgentRow).where(
            HubAgentRow.name == task.lease_holder, HubAgentRow.enabled.is_(True)))
        login = await db.get(HubAgentRow, account.id)
        if row is None or login is None or not login.enabled or login.name != account.name:
            return None
        actor = AgentCtx(row.id, row.name, tuple(row.allow or ()))
        tools = frozenset(name for name in grant["tools"]
                          if isinstance(name, str) and (parts := split_tool_name(name))
                          and tool_allowed(account.allow, *parts, actor=account.name)
                          and tool_allowed(login.allow or (), *parts, actor=login.name)
                          and tool_allowed(actor.allow, *parts, actor=actor.name))
        return Scope(actor, tools)


def ticket_digest(ticket: object) -> str:
    return token_hash(ticket) if isinstance(ticket, str) and 32 <= len(ticket) <= 256 else ""


async def dispatch(account: AgentCtx, rid: Any, method: str, params: dict[str, Any],
                   catalog: Catalog, call: Callable[..., Awaitable[dict]]) -> dict:
    name = params.get("name")
    args = params.get("arguments")
    meta = params.get("_meta")
    key = meta.get("vera/session") if isinstance(meta, dict) else None

    wrapper = method == "tools/call" and name == REGISTER and isinstance(args, dict)
    if wrapper and "session_key" in args:
        key = args["session_key"]
        if not isinstance(key, str):
            key = ""
        name = args.get("tool")
        method = "tools/list" if name is None else "tools/call"
        params = {"name": name, "arguments": args.get("arguments")}

    audit_actor = account.name

    def denied() -> dict:
        record_call(audit_actor, method, "denied", 0,
                    tool=name if isinstance(name, str) and split_tool_name(name) else "")
        return error(rid, -32602, "session or tool unavailable")

    if method == "tools/list" and key is None:
        return success(rid, {"tools": [REGISTER_TOOL]})
    try:
        if method == "tools/call" and name == REGISTER and key is None:
            digest = ticket_digest(args.get("ticket") if isinstance(args, dict) else None)
            if not digest or not await assignment(account, digest):
                return denied()
            key = seal(f"hub-task/{account.id}/{digest}/{int(time.time()) + 900}")
            record_call(account.name, method, "ok", 0, tool=name)
            return success(rid, tool_result({"session_key": key}))
        if not isinstance(key, str) or len(key) > 1024 or not is_encrypted(key):
            return denied()
        purpose, account_id, digest, expires = unseal(key).split("/")
        if purpose != "hub-task" or account_id != str(account.id) or int(expires) <= time.time():
            return denied()
        scope = await assignment(account, digest)
        if scope is None:
            return denied()
        audit_actor = scope.actor.name
        if method == "tools/list":
            tools = await catalog.tools_for(scope.actor.allow, actor=scope.actor.name)
            record_call(scope.actor.name, method, "ok", 0)
            payload = {"tools": [t for t in tools if t["name"] in scope.tools]}
            return success(rid, tool_result(payload) if wrapper else payload)
        if not isinstance(name, str) or name not in scope.tools:
            return denied()

        async def session_granted() -> bool:
            current = await assignment(account, digest)
            return time.time() < int(expires) and current is not None and name in current.tools

        return await call(scope.actor, rid, params, session_granted=session_granted)
    except (InvalidToken, HubKeyMissing, ValueError, KeyError, TypeError, SQLAlchemyError):
        return denied()
