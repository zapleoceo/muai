"""MCP-инструменты проб доступа к проекту (Офис v2, миграция 077, Dot #8939).

Пробу запрашивает и на неё отвечает сам исполнитель — процесс, который будет работать в
workspace: принципал из его токена, экземпляр и эпоха из его handle. Ключей нет. Включаются
поимённо: OFFICE_ACCESS_TOOLS=claude — принципалы, которым можно; пусто — инструментов нет.
Отказ уходит фиксированным кодом (access_rejected:<причина>, stale_instance,
hello_required, tools_disabled — tool_errors), без текста исключения."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared import flags
from vera_shared.office.registry.access_contract import (
    AccessBinding,
    AttestationRejected,
)
from vera_shared.office.registry.access_probes import PgAccessProbes, ProbeAnswer

from vera_mcp import office_probe_binding
from vera_mcp.auth import client_of
from vera_mcp.room_common import Project
from vera_mcp.tool_errors import AccessToolsDisabled, contract_refusals

Handle = Annotated[str, Field(min_length=1, max_length=200)]
Short = Annotated[str, Field(min_length=1, max_length=64)]
Nonce = Annotated[str, Field(min_length=16, max_length=200)]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")]
ENV = "OFFICE_ACCESS_TOOLS"
_BINDING_TEXT = ("room", "project_key", "repo", "principal", "workspace_id", "instance_id")
_BINDING_INT = ("epoch", "grant_version")
_ROOM_RE = re.compile(r"^[a-z0-9_-]{1,64}$")


def allowed_principals() -> frozenset[str]:
    return frozenset(p.strip() for p in flags.text(ENV).split(",") if p.strip())


def enabled() -> bool:
    return bool(allowed_principals())


async def _scope(principal: str, instance: str) -> office_probe_binding.ProbeBinding | None:
    if principal in allowed_principals():
        return None
    return await office_probe_binding.checked(principal, instance)


def _room(room: str) -> str:
    if not _ROOM_RE.match(room):
        raise AttestationRejected("foreign_room")
    return room


def binding_from_wire(raw: dict[str, Any]) -> AccessBinding:
    """Ровно поля AccessBinding с их типами; иначе — не та привязка, что выдана."""
    if set(raw) != {*_BINDING_TEXT, *_BINDING_INT} or not all(
            isinstance(raw[k], str) for k in _BINDING_TEXT) or not all(
            isinstance(raw[k], int) and not isinstance(raw[k], bool) for k in _BINDING_INT):
        raise AttestationRejected("binding_mismatch")
    return AccessBinding(**raw)


async def office_access_probe(ctx: Context, instance: Handle, workspace_id: Short,
                              project: Project, room: Short = "main") -> dict[str, Any]:
    """Только проверка доступа к папке проекта после регистрации. Для входа в Офис используй room_executor_register. Условия пробы — одноразовый nonce на 60 с, привязка и путь workspace от сервера. Проверь workspace своими учётными данными и ответь office_access_result. Request an access probe."""
    principal = client_of(ctx)
    scope = await _scope(principal, instance)
    if scope and (room, project, workspace_id) != (scope.room, scope.project, scope.workspace_id):
        raise AccessToolsDisabled
    issued = await PgAccessProbes(_room(room)).issue(principal, instance, workspace_id,
                                                     project, datetime.now(UTC))
    c = issued.challenge
    return {"ok": True, "nonce": c.nonce, "path": issued.path,
            "binding": c.binding.__dict__, "expires_at": c.expires_at.isoformat()}


async def office_access_result(
    ctx: Context, instance: Handle, nonce: Nonce,
    binding: Annotated[dict[str, Any], Field(max_length=8)],
    ttl_s: Annotated[int, Field(ge=0, le=86_400)] = 2700,
    head: Sha | None = None, remote_head: Sha | None = None,
) -> dict[str, Any]:
    """Только результат проверки папки, для входа используй room_executor_register. Ответ на office_access_probe этим же экземпляром после локальных проверок: привязка как выдана, срок результата ttl_s (не больше 3600). Проба одноразовая, даже после отказа. Answer an access probe."""
    principal = client_of(ctx)
    scope = await _scope(principal, instance)
    bound = binding_from_wire(binding)
    if scope and (not head or not remote_head or
                  (bound.principal, bound.instance_id, bound.epoch, bound.room, bound.project_key,
                   bound.workspace_id, bound.repo) != (principal, scope.instance_id, scope.epoch,
                   scope.room, scope.access_key, scope.workspace_id, scope.repo)):
        raise AccessToolsDisabled
    att = await PgAccessProbes(bound.room).answer(
        principal, instance,
        ProbeAnswer(nonce, bound, timedelta(seconds=ttl_s), head, remote_head),
        datetime.now(UTC))
    return {"ok": True, "project": bound.project_key, "expires_at": att.expires_at.isoformat()}


ACCESS_TOOLS = tuple(contract_refusals(tool) for tool in (
    office_access_probe, office_access_result))
