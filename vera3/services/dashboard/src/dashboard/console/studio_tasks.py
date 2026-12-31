"""Office owner actions for Studio under `/console/api/studio/`.

Office tasks use Room project identifiers. Connected service guards remain separate.
"""
from __future__ import annotations

import hashlib
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import routing_gate
from vera_shared.inbox.delivery import selection
from vera_shared.office import fitness, pm_engine
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.agent_names import shown_model
from vera_shared.office.intake_common import IntakeConflict, office_room
from vera_shared.office.owner_task import console_origin, owner_acts
from vera_shared.office.task_intake import submit
from vera_shared.redact_view import redact_view
from vera_shared.room.jira_only import JIRA_ONLY_TEXT, is_jira_only
from vera_shared.room.task_fields import PROJECT_RE
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import actions, office_pm, pm_first_pass, routes, session
from dashboard.console.contracts import TaskCard
from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.repo import documented_help_decisions

router = APIRouter(prefix="/console/api/studio", dependencies=[Depends(session.require_console)])
WRITE = [Depends(actions.require_same_origin)]


class NewTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    goal: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    project: str = Field(pattern=PROJECT_RE.pattern)
    priority: int | None = Field(default=None, ge=0, le=3)  # None: приоритет по умолчанию (2)
    client_id: str = Field(pattern=r"^[a-f0-9]{32}$")


@router.post("/tasks", dependencies=WRITE)
async def create_owner_task(body: NewTask) -> dict[str, Any]:
    with owner_acts():
        return await create_office_task(body)


async def create_office_task(body: NewTask) -> dict[str, Any]:
    title, goal = redact_view(body.title.strip()), redact_view(body.goal.strip())
    if not title or not goal:
        raise HTTPException(422, "Заполните название и ожидаемый результат")
    if is_jira_only(project=body.project):
        raise HTTPException(409, JIRA_ONLY_TEXT)
    task_id = "studio-" + body.client_id
    room = office_room()
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    async with st.atomic():
        prior = await st.find(repo.RECEIPT, task_id)
        if prior and prior.get("fingerprint"):
            if prior["fingerprint"] != fingerprint:
                raise HTTPException(409, "Этот запрос уже обработан с другими данными")
            return {"task_id": prior["task_id"], "room": room, "created": False,
                    "preparing": bool(prior.get("pm_preparing"))}
        if not prior and (existing := await selection.active_goal(body.project, title, goal)):
            await st.put(repo.RECEIPT, task_id, {"decision": "action", "task_id": existing, "at": st.clock(),
                                                 "fingerprint": fingerprint, "reason": "Повтор действующей цели"})
            return {"task_id": existing, "room": room, "created": False}
        if await office_pm.required(body.project, title, goal):
            key = await office_pm.enqueue(task_id=task_id, project=body.project, title=title, goal=goal,
                                          priority=routing_gate.owner_priority(body.priority, title, goal),
                                          trusted=True)
            pending = await office_pm.preparing(key)
            await st.put(repo.RECEIPT, task_id, {"decision": "action", "task_id": key, "at": st.clock(),
                         "fingerprint": fingerprint, "role": "tech", "pm_preparing": pending,
                         "reason": "Готовится ТЗ PM" if pending else "Повтор действующей цели"})
            return {"task_id": key, "room": room, "created": key == task_id, "preparing": pending}
        description = title + " " + goal
        role = fitness.direct_role(description)
        target, recipient, why = await selection.select_executor(body.project, role, description)
        try:
            made = await submit(
                OfficePrincipal(name="office_dashboard", project=body.project), key=task_id,
                title=title, body=goal, origin=console_origin(),
                result_recipient={"channel": "console"}, task_id=task_id,
                priority=body.priority, suggested=target)
        except IntakeConflict as exc:
            raise HTTPException(409, "Задача уже создана с другими данными. Проверьте очередь") from exc
        created = made["created"]
        if created and recipient:
            await selection.request_pickup(task_id, target, recipient)
        if not prior:
            await st.put(repo.RECEIPT, task_id, {"decision": "action", "task_id": task_id, "at": st.clock(),
                                                 "fingerprint": fingerprint, "role": role,
                                                 "reason": f"Прямое поручение · {body.project}. {why}"})
    return {"task_id": task_id, "room": room, "created": created}


@router.get("/pm-preparations")
async def preparations() -> dict[str, Any]:
    rows = await st.rows(office_pm.KIND, states=(*office_pm.ACTIVE, office_pm.FAILED))
    pending = {row["id"] for row in rows if row["state"] in office_pm.ACTIVE and "room_event_id" in row}
    if pending:
        async with get_session() as db:
            cards = {card.task_id: card for card in await db.scalars(select(Task).where(
                Task.room == office_room(), Task.task_id.in_(pending)))}
            rows = [row for row in rows if row["id"] not in pending
                    or await pm_first_pass.current(db, cards.get(row["id"]), row)]
    if failed := [row["id"] for row in rows if row["state"] == office_pm.FAILED]:
        helps = [row["help_card"] for row in rows if row["state"] == office_pm.FAILED and row.get("help_card")]
        async with get_session() as db:  # somebody has opened the card by hand, nothing is left to repeat
            opened = set(await db.scalars(select(Task.task_id).where(
                Task.room == office_room(), Task.task_id.in_(failed),
                or_(Task.status != "cancelled", ~exists().where(
                    Question.room == Task.room, Question.task_id == Task.task_id, Question.status == "open")))))
            decided = await documented_help_decisions(db, office_room(), helps)
        rows = [row for row in rows if row["state"] != office_pm.FAILED
                or (row["id"] not in opened and row.get("help_card") not in decided)]
    for row in rows:
        if row["state"] in office_pm.ACTIVE and not (
                pm_engine.takes_new() or (pm_engine.enabled() and row.get("engine"))):
            row["reason"] = "ТЗ ждёт, пока PM снова будет брать новые поручения"
    fields = ("title", "project", "at", "attempts", "reason", "complexity", "models",
              "qa_required", "decision_reason", "executor_model", "priority", "help_card", "owner", "next_step")
    return {"items": [{"task_id": row["id"], "status": row["state"],
                       **{k: row[k] for k in fields if k in row},
                       **({"executor_model": shown_model(row["executor_model"])} if "executor_model" in row else {})}
                      for row in rows]}


router.add_api_route("/tasks/{room}/{task_id}", routes.get_task, methods=["GET"],
                     response_model=TaskCard)
router.add_api_route("/tasks/{room}/{task_id}/actions/{action}", actions.task_action,
                     methods=["POST"], dependencies=WRITE)
router.add_api_route("/tasks/{room}/{task_id}/answer", actions.answer,
                     methods=["POST"], dependencies=[*WRITE, *actions.TASK_WRITE])
for path, handler in (("/guards/{key}", actions.set_guard),
                      ("/guards/{key}/rollback", actions.rollback_guard)):
    router.add_api_route(path, handler, methods=["POST"],
                         dependencies=[*WRITE, *actions.GUARD_WRITE])
