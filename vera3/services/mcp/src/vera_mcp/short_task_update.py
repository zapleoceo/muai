"""Короткий набор Офиса: одна команда на весь ход работы по карточке."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from vera_shared.room import estimate, session_runs, task_progress
from vera_shared.room.passport_poll import after_write
from vera_shared.room.session_runs import RunStage, RunState

from vera_mcp.auth import client_of
from vera_mcp.room_common import MAX_LEASE_S, Ident, Instance, Project, Refs, WaitCi
from vera_mcp.room_task_tools import room_task_state, room_task_update, room_task_wait
from vera_mcp.session_usage import Usage
from vera_mcp.short_access import short_tool
from vera_mcp.short_tools import ROOM
from vera_mcp.short_views import filled, passport_hint

Text = Annotated[str | None, Field(min_length=1, max_length=4000)]
Hours = Annotated[float | None, Field(gt=0, le=10_000)]
NO_ESTIMATE = "Впиши, сколько часов твоей работы осталось: remaining_hours."


async def _report(ctx: Context, held: dict[str, Any], progress: str | None, remaining: float | None,
                  reason: str | None) -> dict[str, Any]:
    """Единственное место, где оценка попадает в журнал. Её правила живут в vera_shared/room/estimate.py."""
    return await task_progress.progress(
        room=ROOM, agent=client_of(ctx), **held,
        result=progress or f"Осталось работы: {remaining:g} ч", remaining_hours=remaining,
        estimate_reason=reason)


async def task_update(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context, instance: Instance = None,
    progress: Text = None, estimate_hours: Hours = None, remaining_hours: Hours = None,
    estimate_reason: Annotated[str | None, Field(max_length=500)] = None,
    extend_seconds: Annotated[int | None, Field(ge=60, le=MAX_LEASE_S)] = None,
    wait_seconds: Annotated[int | None, Field(ge=60, le=604_800)] = None, wait_reason: Text = None,
    wait_ci: WaitCi | None = None,
    state: Literal["paused", "review", "resumed", "blocked", "unblocked"] | None = None,
    note: Text = None, next_action: Annotated[str | None, Field(max_length=2000)] = None,
    priority: Annotated[int | None, Field(ge=0, le=3)] = None, project: Project | None = None,
    depends_on: Annotated[list[Ident] | None, Field(max_length=20)] = None,
    refs: Refs = None,
    auto_pickup: bool | None = None,
    responsible: Annotated[str | None, Field(max_length=128)] = None,
    run: RunState | None = None, stage: RunStage | None = None, usage: Usage | None = None,
) -> dict[str, Any]:
    """Ход работы: что сделано (progress), сколько часов твоей работы осталось (estimate_hours в начале, потом remaining_hours, причина роста в estimate_reason), продление, ожидание внешнего события (wait_ci вернёт карточку, когда закончится эта проверка PR). Для state причина пишется в note, остальное правит поля карточки, run отмечает начало и конец твоей работы, к run=stop приложи usage из журнала клиента (scripts/session_usage.sh)."""
    if (wait_seconds is None) != (wait_reason is None):
        raise ToolError("Для ожидания нужны оба поля: wait_seconds и wait_reason.")
    if wait_ci and wait_seconds is None:
        raise ToolError("К wait_ci нужны wait_seconds и wait_reason: срок страхует, если GitHub не ответит.")
    if state and not note:
        raise ToolError("Для state напиши причину в note.")
    if stage and run != "start" or usage and run != "stop":
        raise ToolError("stage указывают при run=start, usage при run=stop.")
    remaining = remaining_hours if remaining_hours is not None else estimate_hours
    if estimate_reason and not progress and remaining is None:
        raise ToolError("К estimate_reason нужна оценка: remaining_hours.")
    fields = {key: value for key, value in {
        "extend_seconds": extend_seconds, "note": None if state else note, "next_action": next_action,
        "priority": priority, "project": project, "depends_on": depends_on, "refs": refs,
        "auto_pickup": auto_pickup, "responsible": responsible}.items() if value is not None}
    held = {"task_id": task_id, "fencing_token": fencing_token, "instance": instance}
    task: dict[str, Any] | None = None
    grown = False
    marked: dict[str, Any] = {}
    if run:
        marked = await session_runs.report_run(
            room=ROOM, agent=client_of(ctx), **held, state=run, stage=stage or "work",
            usage=[used.model_dump(exclude_none=True) for used in usage or []])
        task = marked["task"]
    if fields:
        task = (await room_task_update(**held, ctx=ctx, **fields))["task"]
    if progress or remaining is not None:
        task = await _report(ctx, held, progress, remaining, estimate_reason)
        grown = task.get("estimate_hint") == estimate.HINT_REASON
    if state:
        task = (await room_task_state(**held, ctx=ctx, state=state, reason=note))["task"]
    if wait_seconds is not None:  # последним: запись о ходе работы снимает ожидание
        task = (await room_task_wait(**held, ctx=ctx, until_seconds=wait_seconds, reason=wait_reason,
                                     ci=wait_ci))["task"]
    if task is None:
        raise ToolError("Нечего менять: передай progress, оценку, ожидание, продление, run или поле карточки.")
    hint = NO_ESTIMATE if remaining is None and task.get("estimate_hours") is None else None
    if grown:
        hint = estimate.HINT_REASON
    return {"ok": True, "status": task["status"], "lease_until": task["lease_until"],
            **filled({"waiting_until": task["waiting_until"], "estimate": hint, "run": marked.get("run"),
                      "wait_ci": task.get("wait_ci"), "wait_hint": task.get("wait_hint")}),
            **passport_hint(await after_write(client_of(ctx), instance))}


UPDATE_TASK_TOOLS = (short_tool(task_update),)
