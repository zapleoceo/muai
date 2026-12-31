"""Assignments that outlive their request: start by key, run in the background, read by number.

Rows live in the Studio documents (kind `assignment`). The dashboard is a single process, so an
unfinished row that is absent from `_live` was cut short by a restart.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.pult_bridge import ACTOR
from vera_shared.redact_view import redact_view

from dashboard.console.agent_prompts import WRITE
from dashboard.console.employee_tasks import Assignment, assign_employee
from dashboard.console.studio_team import state

KIND = "assignment"
RECENT = 5
KEEP = timedelta(days=90)
SAVE_PAUSES_S = (1, 5, 15, 60)
T = ("Работа прервалась: Пульт перезапустился до записи результата. Обращение к модели могло быть уже оплачено, "
        "новое поручение оплачивается отдельно.")
T = TypeVar("T")
router = APIRouter()
log = logging.getLogger(__name__)
#: rows that run now, and finished ones until the database has them
_live: dict[str, state.Row] = {}
_tasks: set[asyncio.Task[Any]] = set()


class NewAssignment(Assignment):
    request_id: str | None = Field(None, pattern=r"^[A-Za-z0-9-]{8,64}$", description=(
        "Свой ключ, например UUID. С ним ответ приходит сразу, ход и результат даёт "
        "GET agents/assignments/{assignment_id}, повтор с тем же ключом продолжает прежнее поручение. "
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
    result_parts: list[tuple[str, str | None]] | None = None
    error: str | None = None


class AssignmentList(BaseModel):
    items: list[AssignmentView]


async def _view(row: state.Row) -> AssignmentView:
    key = row["id"]
    if key in _live:
        row = _live[key]
    elif row["state"] == "running":
        # Leaving `_live` follows the commit of the outcome, so a second read sees it. Still running: a restart.
        row = await state.find(KIND, key) or row
        if row["state"] == "running":
            await _resume(row)
    return AssignmentView(**{**row, "task": row["job"]["task"], "read_only": row["job"]["read_only"]})


def _spawn(work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    task = asyncio.create_task(work, name="assignment")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def _save(row: state.Row) -> None:
    """Without the database the paid answer stays readable from memory until a restart."""
    for pause in (*SAVE_PAUSES_S, None):
        try:
            await state.put(KIND, row["id"], row)
        except Exception as exc:
            # The type only: the text of a database error carries the task and the answer.
            log.error("Assignment outcome is not saved: %s", type(exc).__name__)
        else:
            _live.pop(row["id"], None)
            return
        if pause is not None:
            await asyncio.sleep(pause)


async def _run(row: state.Row, job: Assignment) -> state.Row:
    actor = ACTOR.set(row.get("by"))
    try:
        end = {"state": "done", **await assign_employee(job)}
    except HTTPException as exc:
        end = {"state": "failed", "error": exc.detail, "status": exc.status_code}
    except Exception as exc:
        log.error("Assignment failed: %s", type(exc).__name__)
        end = {"state": "failed", "error": "Внутренняя ошибка Пульта. Результата нет.", "status": 500}
    finally:
        ACTOR.reset(actor)
    row = _live[row["id"]] = {**row, **end}
    _spawn(_save(row))
    return row


async def _resume(row: state.Row) -> asyncio.Task[state.Row] | None:
    claimed = False
    try:
        async with state.atomic():
            current = await state.require(KIND, row["id"])
            if current["state"] != "running" or current["id"] in _live:
                return None
            job = Assignment(**current["job"])
            _live[current["id"]], claimed = current, True
    except BaseException:
        if claimed:
            _live.pop(row["id"], None)
        raise
    return _spawn(_run(current, job))


async def recover() -> None:
    """Resume stored assignments in the dashboard process that also serves new assignments."""
    for row in await state.rows(KIND, states=("running",)):
        await _resume(row)


async def recovery_loop() -> None:
    while True:
        try:
            await recover()
        except Exception as exc:
            log.error("Assignment recovery: %s", type(exc).__name__)
        await asyncio.sleep(SAVE_PAUSES_S[-1])


async def stop() -> None:
    for task in list(_tasks):
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    _live.clear()


async def _start(job: NewAssignment) -> tuple[state.Row, asyncio.Task[state.Row] | None]:
    """The row of this key and its new or resumed task, if any."""
    key, body = job.request_id or str(uuid4()), job.model_dump(exclude={"request_id"})
    now, created = datetime.now(UTC), False
    try:
        async with state.atomic():
            row = await state.find(KIND, key)
            if row is None:
                await state.drop_older(KIND, (now - KEEP).isoformat())
                row = await state.put(KIND, key, {
                    "at": now.isoformat(timespec="milliseconds"),
                    "state": "running", "job": body, "role": job.role, "by": ACTOR.get()})
                # Marked before the commit: a reader must not take the new row for an interrupted one.
                _live[key], created = row, True
    except BaseException as exc:
        if created:
            _live.pop(key, None)
        if isinstance(exc, SQLAlchemyError):
            log.error("Assignment is not stored: %s", type(exc).__name__)
            raise HTTPException(503, "Пульт не записал поручение, работа не начата. Повторите.") from None
        raise
    if not created:
        if row["job"] != body:
            raise HTTPException(409, "Этот ключ уже занят другим поручением.")
        return row, await _resume(row) if row["state"] == "running" else None
    return row, _spawn(_run(row, job))


@router.post("/agents/assign", dependencies=WRITE)
async def assign(job: NewAssignment) -> dict:
    """Поручить задачу сотруднику или прочитать источник."""
    if redact_view(job.task) != job.task:
        raise HTTPException(422, "Удалите из поручения секреты и данные доступа.")
    row, task = await _start(job)
    if job.request_id or task is None:
        return (await _view(row)).model_dump(mode="json")
    row = await asyncio.shield(task)
    if row["state"] == "failed":
        raise HTTPException(row["status"], row["error"])
    return {key: row[key] for key in ("id", "role", "tool", "reason", "result")}


@router.get("/agents/assignments")
async def recent_assignments() -> AssignmentList:
    """Все идущие и пять последних поручений с ходом и результатом."""
    live = dict(_live)
    rows = {**live, **{row["id"]: row for row in await state.rows(KIND, RECENT)}}
    views = [await _view(row) for row in rows.values()]
    return AssignmentList(items=sorted(views, key=lambda view: (view.at, view.id), reverse=True))


@router.get("/agents/assignments/{assignment_id}")
async def assignment(assignment_id: str) -> AssignmentView:
    """Ход и результат поручения по номеру из POST agents/assign."""
    row = await state.find(KIND, assignment_id)
    if row is None:
        raise HTTPException(404, "Поручения с таким номером нет.")
    return await _view(row)
