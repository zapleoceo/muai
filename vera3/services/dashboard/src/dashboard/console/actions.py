"""Действия владельца: те же функции, что у кнопок `/tasks`; свои правила не заводятся."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from vera_shared.office import agent_answer
from vera_shared.room import privacy
from vera_shared.room.handoff import HandoffError
from vera_shared.room.owner_actions import (
    OWNER_AGENT,
    OWNER_DEFAULT_REASON,
    resume_holder_pause,
)
from vera_shared.room.questions import QuestionNotFound, QuestionState
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.tasks import StaleLease, TaskBusy, TaskNotFound
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import (
    card_link_edit,
    deps,
    pm_handoff,
    protected,
    session,
    task_notes,
)
from dashboard.console.agents_contracts import DispatcherMode
from dashboard.console.agents_dispatcher import set_dispatcher_mode
from dashboard.console.contracts import GuardMode, TaskCard
from dashboard.console.ports import (
    GuardConflict,
    GuardNotFound,
    GuardStore,
    NotAvailable,
)
from dashboard.console.queue_view import task_card
from dashboard.console.waits import reads_personal
from dashboard.csrf import same_origin_or_403
from dashboard.tasks_service import (
    owner_close_question,
    owner_move,
    owner_pause,
    owner_resolve_wait,
    submit_answer,
    task_exists,
)


def require_same_origin(request: Request) -> None:
    if same_origin_or_403(request) is not None:
        raise HTTPException(403, "cross-origin request refused")


async def existing_task(room: str, task_id: str) -> None:
    """Any project label is accepted. The card itself is not built."""
    if not await task_exists(room, task_id):
        raise HTTPException(404, "задача не найдена")


async def full_task(room: str, task_id: str) -> TaskCard:
    task = await task_card(room, task_id)
    if task is None:
        raise HTTPException(404, "задача не найдена")
    return task


def editable_guard(key: str) -> None:
    if protected.is_protected_guard(key):
        raise HTTPException(403, protected.GUARD_REFUSED)


TASK_WRITE = [Depends(existing_task)]
GUARD_WRITE = [Depends(editable_guard)]
router = APIRouter(prefix="/console/api", dependencies=[
    Depends(session.require_console), Depends(require_same_origin)])


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)


# Кнопки задачи в Пульте: владельцу причина по желанию; агенту через MCP (ACTOR) — по-прежнему обязательна.
class TaskActionBody(BaseModel):
    reason: str = Field(default="", max_length=MAX_TEXT_CHARS)
    request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")  # ключ повтора «Отложить»


class AnswerBody(BaseModel):
    qid: int = Field(ge=1, le=2**31 - 1)
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)


class CloseQuestionBody(ReasonBody):
    qid: int = Field(ge=1, le=2**31 - 1)
    expected_fencing_token: int = Field(ge=0, le=2**62)


class GuardBody(ReasonBody):
    mode: GuardMode
    expected_version: int = Field(ge=0)


class PersonalBody(BaseModel):
    personal: bool = Field(strict=True)


class RollbackBody(ReasonBody):
    to_version: int = Field(ge=1)
    expected_version: int = Field(ge=0)


class DispatcherModeBody(BaseModel):
    mode: DispatcherMode


async def _run(call: Callable[[], Awaitable[Any]]) -> dict[str, bool]:
    try:
        result = await call()
    except (TaskNotFound, QuestionNotFound, GuardNotFound) as e:
        raise HTTPException(404, str(e)) from e
    except (TaskBusy, StaleLease, HandoffError, QuestionState, GuardConflict, NotAvailable) as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if isinstance(result, dict) and result.get("changed") is False:
        return {"ok": True, "changed": False}  # Пульт не пишет об успехе
    return {"ok": True}


@router.post("/tasks/{room}/{task_id}/answer", dependencies=TASK_WRITE)
async def answer(room: str, task_id: str, body: AnswerBody) -> dict[str, bool]:
    if agent := agent_answer.caller():
        return await _run(lambda: agent_answer.submit(room, task_id, body.qid, body.text, agent))
    return await _run(lambda: submit_answer(room, task_id, body.qid, body.text))


@router.post("/tasks/{room}/{task_id}/notes", dependencies=TASK_WRITE)
async def add_note(room: str, task_id: str, body: task_notes.NoteBody) -> dict[str, bool]:
    return await _run(lambda: task_notes.append_note(room, task_id, body))


@router.post("/tasks/{room}/{task_id}/links", dependencies=TASK_WRITE)
async def edit_link(room: str, task_id: str, body: card_link_edit.LinkBody) -> dict[str, bool]:
    return await _run(lambda: card_link_edit.edit_link(room, task_id, body))


@router.post("/tasks/{room}/{task_id}/personal")
async def set_card_personal(room: str, task_id: str, body: PersonalBody) -> dict[str, bool]:
    return await _run(lambda: privacy.mark_card(
        room=room, task_id=task_id, personal=body.personal, agent="owner", source_kind=HUMAN))


@router.put("/agents/dispatcher-mode")
async def dispatcher_mode(body: DispatcherModeBody) -> dict[str, bool]:
    return await _run(lambda: set_dispatcher_mode(body.mode))


@router.post("/tasks/{room}/{task_id}/handoff")
async def offer_task(room: str, task_id: str, body: pm_handoff.OfferBody,
                     card: Annotated[TaskCard, Depends(full_task)]) -> dict[str, bool]:
    if not card.handoff or not card.item.holder:
        raise HTTPException(409, "Нет доступной для передачи аренды PM")
    if body.to not in card.handoff.recipients:
        raise HTTPException(422, "Выберите другого исполнителя")
    return await _run(lambda: pm_handoff.send(room, task_id, body, card.item.holder.agent))


@router.post("/tasks/{room}/{task_id}/close-question", dependencies=TASK_WRITE)
async def close_question(room: str, task_id: str, body: CloseQuestionBody) -> dict[str, bool]:
    return await _run(lambda: owner_close_question(
        room, task_id, body.qid, body.reason, body.expected_fencing_token))


@router.post("/tasks/{room}/{task_id}/actions/{action}")
async def task_action(room: str, task_id: str, action: str,
                      body: TaskActionBody | None = None) -> dict[str, bool]:
    reason = body.reason.strip() if body else ""
    agent = agent_answer.caller()
    if not reason and agent:
        raise HTTPException(422, "agent must give a reason")
    reason = reason or OWNER_DEFAULT_REASON
    calls: dict[str, Callable[[], Awaitable[Any]]] = {
        "pause": lambda: owner_pause(room, task_id, reason, paused=True),
        "resume": lambda: owner_pause(room, task_id, reason, paused=False),
        # The executor's own pause, lifted under the name of the caller. The owner's pause stays.
        "resume_holder": lambda: resume_holder_pause(
            room=room, task_id=task_id, reason=reason, actor=agent or OWNER_AGENT,
            curator=reads_personal(), via="pult_mcp" if agent else "dashboard"),
        "wait_resolve": lambda: owner_resolve_wait(room, task_id, reason),
        "continue": lambda: owner_move(room, task_id, reason, action="continue"),
        "snooze": lambda: owner_move(room, task_id, reason, action="snooze",
                                     request_id=body.request_id if body else None),
        "cancel": lambda: owner_move(room, task_id, reason, action="cancel"),
    }
    if action not in calls:
        raise HTTPException(404, "unknown action")
    return await _run(calls[action])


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
