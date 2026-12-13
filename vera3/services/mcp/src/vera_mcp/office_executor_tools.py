"""MCP-инструменты реестра исполнителей Офиса v2 (E1, тень): hello, wait, проба, состояние.

Включаются поимённо: OFFICE_EXECUTOR_TOOLS=claude[,codex] — список принципалов, которым
можно звать инструменты (канарейка по одному токену); пусто — инструментов нет. Принципал
— из токена, экземпляр — handle из room_instance_hello. Задач они не выдают: в E1 office_wait несёт только пробы живости,
ready ставит только засчитанная проба, а доступ к проекту проба не подтверждает."""
from __future__ import annotations

import os
from datetime import datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office.registry import enrollment, probing

from vera_mcp.auth import client_of
from vera_mcp.room_common import Project
from vera_mcp.tool_errors import ToolsDisabled, contract_refusals

Handle = Annotated[str, Field(min_length=1, max_length=200)]
Short = Annotated[str, Field(min_length=1, max_length=64)]
ENV = "OFFICE_EXECUTOR_TOOLS"


def allowed_principals() -> frozenset[str]:
    return frozenset(p.strip() for p in os.environ.get(ENV, "").split(",") if p.strip())


def enabled() -> bool:
    return bool(allowed_principals())


def _principal(ctx: Context) -> str:
    principal = client_of(ctx)
    if principal not in allowed_principals():
        raise ToolsDisabled(f"office executor tools are not enabled for {principal}")
    return principal


async def office_hello(
    ctx: Context, instance: Handle, runtime: Short,
    machine: Annotated[str, Field(min_length=1, max_length=128)],
    account: Short | None = None,
    projects_available: Annotated[list[Project], Field(max_length=32)] | None = None,
    max_parallel: Annotated[int, Field(ge=1, le=16)] = 1,
) -> dict[str, Any]:
    """Зарегистрировать этот экземпляр исполнителем Офиса (instance — handle из room_instance_hello). Статус enrolling; ready даст только проба из office_wait. projects_available — заявка, доступ к проекту сервер проверяет сам. Register as an Office executor."""
    claim = enrollment.HelloClaim(runtime, machine, account, tuple(projects_available or ()),
                                  max_parallel)
    return {"ok": True, **await enrollment.office_hello(_principal(ctx), instance, claim)}


async def office_wait(ctx: Context, instance: Handle) -> dict[str, Any]:
    """Опрос Офиса: продлевает живую готовность и выдаёт пробу (probe_id, challenge), если нужна. Ответь на неё office_probe_result. Poll for probes."""
    return {"ok": True, **await probing.office_wait(_principal(ctx), instance)}


async def office_probe_result(
    ctx: Context, instance: Handle, probe_id: Short,
    answer: Annotated[str, Field(min_length=1, max_length=200)],
) -> dict[str, Any]:
    """Ответ на пробу из office_wait: верни challenge как есть. Повтор того же ответа безопасен: вернёт исход той пробы, а текущую готовность — в current_status/current_ready_until. Answer a readiness probe."""
    reply = await probing.office_probe_result(_principal(ctx), instance, probe_id, answer)
    verdict, current = reply.verdict, reply.current_ready_until
    return {"ok": True, "status": verdict.status, "passed": verdict.passed,
            "ready_until": verdict.ready_until.isoformat() if verdict.ready_until else None,
            "current_status": reply.current_status,
            "current_ready_until": current.isoformat() if current else None}


async def office_state(
    ctx: Context, instance: Handle,
    status: Literal["busy", "sleeping", "quota", "offline"],
    quota_state: Literal["ok", "low", "exhausted"] = "ok",
    quota_reset_at: datetime | None = None,
) -> dict[str, Any]:
    """Сообщить о себе: занят, сплю, квота, offline. ready выставить нельзя. Report own state."""
    status_now = await enrollment.office_state(_principal(ctx), instance, status, quota_state,
                                               quota_reset_at)
    return {"ok": True, "status": status_now}


EXECUTOR_TOOLS = tuple(contract_refusals(tool) for tool in (
    office_hello, office_wait, office_probe_result, office_state))
