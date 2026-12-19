"""Действия владельца: те же функции, что у кнопок `/tasks`; свои правила не заводятся."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from vera_shared.room.questions import QuestionNotFound, QuestionState
from vera_shared.room.tasks import StaleLease, TaskBusy, TaskNotFound

from dashboard.console import deps, protected, session
from dashboard.console.contracts import GuardMode
from dashboard.console.ports import (
    GuardConflict,
    GuardNotFound,
    GuardStore,
    NotAvailable,
)
from dashboard.console.queue_view import task_card
from dashboard.csrf import same_origin_or_403
from dashboard.tasks_service import (
    owner_close_question,
    owner_move,
    owner_pause,
    owner_recover,
    owner_resolve_wait,
    owner_start,
    submit_answer,
)


def require_same_origin(request: Request) -> None:
    if same_origin_or_403(request) is not None:
        raise HTTPException(403, "cross-origin request refused")


async def writable_task(room: str, task_id: str) -> None:
    """Every owner write to a task, classic console and Studio alike, passes here first."""
    task = await task_card(room, task_id)
    if task is None:
        raise HTTPException(404, "задача не найдена")
    if protected.is_protected_task(task.item.project, task_id):
        raise HTTPException(403, protected.TASK_REFUSED)


def editable_guard(key: str) -> None:
    if protected.is_protected_guard(key):
        raise HTTPException(403, protected.GUARD_REFUSED)


TASK_WRITE = [Depends(writable_task)]
GUARD_WRITE = [Depends(editable_guard)]
router = APIRouter(prefix="/console/api", dependencies=[
    Depends(session.require_console), Depends(require_same_origin)])


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class AnswerBody(BaseModel):
    qid: int = Field(ge=1, le=2**31 - 1)
    text: str = Field(min_length=1, max_length=8000)


class CloseQuestionBody(ReasonBody):
    qid: int = Field(ge=1, le=2**31 - 1)
    expected_fencing_token: int = Field(ge=0, le=2**62)


class RecoverBody(BaseModel):
    expected_fencing_token: int = Field(ge=0, le=2**62)
    stop_source: str = Field(min_length=1, max_length=2000)
    effects: str = Field(min_length=1, max_length=2000)
    residual_risk_ack: bool = False
    run_ref: str | None = Field(default=None, max_length=500)
    stop_ref: str | None = Field(default=None, max_length=500)


class StartBody(BaseModel):
    expected_fencing_token: int = Field(ge=0, le=2**62)
    status: Literal["keep", "open"] = "keep"
    clear_wait: bool = False
    auto_pickup: Literal["keep", "on", "off"] = "keep"
    reason: str | None = Field(default=None, max_length=2000)


class GuardBody(ReasonBody):
    mode: GuardMode
    expected_version: int = Field(ge=0)


class RollbackBody(ReasonBody):
    to_version: int = Field(ge=1)
    expected_version: int = Field(ge=0)


async def _run(call: Callable[[], Awaitable[Any]]) -> dict[str, bool]:
    try:
        await call()
    except (TaskNotFound, QuestionNotFound, GuardNotFound) as e:
        raise HTTPException(404, str(e)) from e
    except (TaskBusy, StaleLease, QuestionState, GuardConflict, NotAvailable) as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return {"ok": True}


@router.post("/tasks/{room}/{task_id}/answer", dependencies=TASK_WRITE)
async def answer(room: str, task_id: str, body: AnswerBody) -> dict[str, bool]:
    return await _run(lambda: submit_answer(room, task_id, body.qid, body.text))


@router.post("/tasks/{room}/{task_id}/close-question", dependencies=TASK_WRITE)
async def close_question(room: str, task_id: str, body: CloseQuestionBody) -> dict[str, bool]:
    return await _run(lambda: owner_close_question(
        room, task_id, body.qid, body.reason, body.expected_fencing_token))


@router.post("/tasks/{room}/{task_id}/actions/{action}", dependencies=TASK_WRITE)
async def task_action(room: str, task_id: str, action: str, body: ReasonBody) -> dict[str, bool]:
    calls: dict[str, Callable[[], Awaitable[Any]]] = {
        "pause": lambda: owner_pause(room, task_id, body.reason, paused=True),
        "resume": lambda: owner_pause(room, task_id, body.reason, paused=False),
        "wait_resolve": lambda: owner_resolve_wait(room, task_id, body.reason),
        "continue": lambda: owner_move(room, task_id, body.reason, action="continue"),
        "snooze": lambda: owner_move(room, task_id, body.reason, action="snooze"),
        "cancel": lambda: owner_move(room, task_id, body.reason, action="cancel"),
    }
    if action not in calls:
        raise HTTPException(404, "unknown action")
    return await _run(calls[action])


@router.post("/tasks/{room}/{task_id}/recover", dependencies=TASK_WRITE)
async def recover(room: str, task_id: str, body: RecoverBody) -> dict[str, bool]:
    """Снять зависшую аренду: тот же `recovery.recover`, что был у `/tasks/.../recover`."""
    return await _run(lambda: owner_recover(
        room, task_id, body.expected_fencing_token, stop_source=body.stop_source,
        effects=body.effects, residual_risk_ack=body.residual_risk_ack,
        run_ref=body.run_ref, stop_ref=body.stop_ref))


@router.post("/tasks/{room}/{task_id}/start", dependencies=TASK_WRITE)
async def start(room: str, task_id: str, body: StartBody) -> dict[str, bool]:
    """Вернуть задачу в работу после восстановления: `recovery.start`."""
    return await _run(lambda: owner_start(
        room, task_id, body.expected_fencing_token, status=body.status,
        clear_wait=body.clear_wait, auto_pickup=body.auto_pickup, reason=body.reason))


@router.post("/guards/{key}", dependencies=GUARD_WRITE)
async def set_guard(key: str, body: GuardBody,
                    store: Annotated[GuardStore, Depends(deps.guard_store)]) -> dict[str, bool]:
    return await _run(lambda: store.set_mode(
        key, body.mode, reason=body.reason, expected_version=body.expected_version))


@router.post("/guards/{key}/rollback", dependencies=GUARD_WRITE)
async def rollback_guard(
        key: str, body: RollbackBody,
        store: Annotated[GuardStore, Depends(deps.guard_store)]) -> dict[str, bool]:
    return await _run(lambda: store.rollback(
        key, body.to_version, reason=body.reason, expected_version=body.expected_version))
