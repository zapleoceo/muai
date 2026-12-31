"""Короткий набор Офиса: одна команда на весь ход работы по карточке."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from vera_shared.room import task_change
from vera_shared.room.passport_poll import after_write
from vera_shared.room.session_runs import RunStage, RunState
from vera_shared.room.task_steps import steps_count
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp.auth import client_of
from vera_mcp.room_common import (
    MAX_LEASE_S,
    Ident,
    Instance,
    Links,
    Project,
    Refs,
    StepDone,
    Steps,
    WaitCi,
)
from vera_mcp.room_redact import task_view
from vera_mcp.session_usage import Usage
from vera_mcp.short_access import short_tool
from vera_mcp.short_tools import ROOM
from vera_mcp.short_views import filled, passport_hint
from vera_mcp.tool_boundary import answer_for

Text = Annotated[str | None, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
Hours = Annotated[float | None, Field(gt=0, le=10_000)]
STEPS = {"run": "начало или конец работы (run)", "fields": "поля карточки", "progress": "ход работы и оценка",
         "estimate_only": "оценка остатка", "state": "состояние (state)", "wait": "ожидание"}
NO_ESTIMATE = "Впиши первую оценку оставшихся часов в remaining_hours. При увеличении укажи estimate_reason."


async def task_update(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context, instance: Instance = None,
    progress: Text = None, estimate_hours: Hours = None, remaining_hours: Hours = None,
    estimate_reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    extend_seconds: Annotated[int | None, Field(ge=60, le=MAX_LEASE_S)] = None,
    wait_seconds: Annotated[int | None, Field(ge=60, le=604_800)] = None, wait_reason: Text = None,
    wait_ci: WaitCi | None = None,
    state: Literal["paused", "review", "resumed", "blocked", "unblocked"] | None = None,
    note: Text = None, next_action: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    priority: Annotated[int | None, Field(ge=0, le=3)] = None, project: Project | None = None,
    depends_on: Annotated[list[Ident] | None, Field(max_length=20)] = None,
    refs: Refs = None,
    auto_pickup: bool | None = None,
    responsible: Annotated[str | None, Field(max_length=128)] = None,
    run: RunState | None = None, stage: RunStage | None = None, usage: Usage | None = None,
    steps: Steps = None, step_done: StepDone = None, links: Links = None,
) -> dict[str, Any]:
    """Ход работы: что сделано (progress), сколько часов твоей работы осталось (estimate_hours в начале, потом remaining_hours, причина роста в estimate_reason), продление, ожидание внешнего события (wait_ci вернёт карточку, когда закончится эта проверка PR). Для state причина пишется в note, остальное правит поля карточки, run отмечает начало и конец твоей работы, к run=stop приложи usage из журнала клиента (scripts/session_usage.sh), большую работу веди шагами в этой же карточке: steps заменяет весь список, step_done отмечает сделанным шаг с этим номером."""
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
        "auto_pickup": auto_pickup, "responsible": responsible,
        "steps": steps, "step_done": step_done, "links": links}.items() if value is not None}
    steps = {name: values for name, values in {
        "run": run and {"state": run, "stage": stage or "work",
                        "usage": [used.model_dump(exclude_none=True) for used in usage or []]},
        "fields": fields,
        "progress": progress and {"result": progress, "remaining_hours": remaining, "estimate_reason": estimate_reason},
        "estimate_only": progress is None and remaining is not None and {
            "remaining_hours": remaining, "estimate_reason": estimate_reason},
        "state": state and {"state": state, "reason": note},
        "wait": wait_seconds is not None and {
            "until_seconds": wait_seconds, "reason": wait_reason, "ci": wait_ci and wait_ci.model_dump()},
    }.items() if values}
    if not steps:
        raise ToolError("Нечего менять: передай progress, оценку, ожидание, продление, run или поле карточки.")
    try:
        changed = await task_change.change(room=ROOM, task_id=task_id, agent=client_of(ctx),
                                           fencing_token=fencing_token, instance=instance, **steps)
    except task_change.StepRefused as refused:
        raise ToolError(f"{answer_for(refused.cause, 'task_update', undone=True)}\n"
                        f"Отказал шаг: {STEPS[refused.step]}. Из этого вызова ничего не записано.") from refused
    task = task_view(changed.task)
    hint = NO_ESTIMATE if remaining is None and task.get("estimate_hours") is None else None
    return {"ok": True, "status": task["status"], "lease_until": task["lease_until"],
            **filled({"waiting_until": task["waiting_until"], "estimate": hint, "run": changed.run,
                      "steps": steps_count(task.get("steps")),
                      "wait_ci": task.get("wait_ci"), "wait_hint": task.get("wait_hint")}),
            **passport_hint(await after_write(client_of(ctx), instance))}


UPDATE_TASK_TOOLS = (short_tool(task_update),)
