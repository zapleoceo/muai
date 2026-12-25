"""Assignments that outlive their request: start by key, run in the background, read by number.

Rows live in the Studio documents (kind `assignment`). The dashboard is a single process, so an
unfinished row without a task in `_running` was cut short by a restart.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from vera_shared.pult_bridge import ACTOR
from vera_shared.redact_view import redact_view

from dashboard.console.agent_prompts import WRITE
from dashboard.console.employee_tasks import Assignment, assign_employee
from dashboard.console.studio_team import state

KIND = "assignment"
RECENT = 5
LOST = "Работа прервалась: Пульт перезапустился или не сохранил ответ. Результата нет, поручите ещё раз."
router = APIRouter()
log = logging.getLogger(__name__)
_running: dict[str, asyncio.Task[state.Row] | None] = {}


class NewAssignment(Assignment):
    request_id: str | None = Field(None, pattern=r"^[A-Za-z0-9-]{8,64}$", description=(
        "Свой ключ, например UUID. С ним ответ приходит сразу, ход и результат даёт "
        "GET agents/assignments/{assignment_id}, повтор с тем же ключом ничего не запускает. "
        "Без ключа вызов ждёт готовый результат."))


class AssignmentView(BaseModel):
    id: str
    at: datetime
    state: Literal["running", "done", "failed"]
    task: str
    read_only: bool
    role: str
    #: имя агента, который дал поручение; None — владелец
    by: str | None = None
    tool: str | None = None
    reason: str | None = None
    result: str | None = None
    error: str | None = None


class AssignmentList(BaseModel):
    items: list[AssignmentView]


def _view(row: state.Row) -> AssignmentView:
    if row["state"] == "running" and row["id"] not in _running:
        row = {**row, "state": "failed", "error": LOST}
    return AssignmentView(**{**row, "task": row["job"]["task"], "read_only": row["job"]["read_only"]})


async def _run(row: state.Row, job: Assignment) -> state.Row:
    try:
        end = {"state": "done", **await assign_employee(job)}
    except HTTPException as exc:
        end = {"state": "failed", "error": exc.detail, "status": exc.status_code}
    except Exception as exc:
        log.error("Assignment failed: %s", type(exc).__name__)
        end = {"state": "failed", "error": "Внутренняя ошибка Пульта. Результата нет.", "status": 500}
    return await state.put(KIND, row["id"], {**row, **end})


async def _start(job: NewAssignment) -> tuple[state.Row, asyncio.Task[state.Row] | None]:
    """The row of this key. The task comes only with the call that created it."""
    key, body = job.request_id or str(uuid4()), job.model_dump(exclude={"request_id"})
    created = False
    try:
        async with state.atomic():
            row = await state.find(KIND, key)
            if row is None:
                row = await state.put(KIND, key, {
                    "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                    "state": "running", "job": body, "role": job.role, "by": ACTOR.get()})
                # Marked before the commit: a reader must not take the new row for an interrupted one.
                _running[key], created = None, True
    except BaseException:
        if created:
            _running.pop(key, None)
        raise
    if not created:
        if row["job"] != body:
            raise HTTPException(409, "Этот ключ уже занят другим поручением.")
        return row, None
    task = _running[key] = asyncio.create_task(_run(row, job), name="assignment")
    task.add_done_callback(lambda _: _running.pop(key, None))
    return row, task


@router.post("/agents/assign", dependencies=WRITE)
async def assign(job: NewAssignment) -> dict:
    """Поручить задачу сотруднику или прочитать источник."""
    if redact_view(job.task) != job.task:
        raise HTTPException(422, "Удалите из поручения секреты и данные доступа.")
    row, task = await _start(job)
    if job.request_id or task is None:
        return _view(row).model_dump(mode="json")
    row = await asyncio.shield(task)
    if row["state"] == "failed":
        raise HTTPException(row["status"], row["error"])
    return {key: row[key] for key in ("id", "role", "tool", "reason", "result")}


@router.get("/agents/assignments")
async def recent_assignments() -> AssignmentList:
    """Последние поручения с ходом и результатом."""
    return AssignmentList(items=[_view(row) for row in await state.rows(KIND, RECENT)])


@router.get("/agents/assignments/{assignment_id}")
async def assignment(assignment_id: str) -> AssignmentView:
    """Ход и результат поручения по номеру из POST agents/assign."""
    row = await state.find(KIND, assignment_id)
    if row is None:
        raise HTTPException(404, "Поручения с таким номером нет.")
    return _view(row)
