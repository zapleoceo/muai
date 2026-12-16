"""Office owner actions for Studio under `/console/api/studio/`.

Same handlers and the same connected-project restriction as the classic console routes
(`actions.writable_task`, `actions.editable_guard`); new tasks only for Vera, Office, AIbroker.
"""
from __future__ import annotations

import hashlib
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room.task_open import open_task

from dashboard.console import actions, routes, session
from dashboard.console.contracts import TaskCard
from dashboard.console.inbox import repo, selection
from dashboard.console.inbox.policy import STEP
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/studio", dependencies=[Depends(session.require_console)])
WRITE = [Depends(actions.require_same_origin)]


class NewTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=300)
    goal: str = Field(min_length=1, max_length=1800)
    project: Literal["Vera", "Office", "AIbroker"]
    priority: int = Field(ge=0, le=3)
    client_id: str = Field(pattern=r"^[a-f0-9]{32}$")


@router.post("/tasks", dependencies=WRITE)
async def create_office_task(body: NewTask) -> dict[str, Any]:
    title, goal = redact_view(body.title.strip()), redact_view(body.goal.strip())
    if not title or not goal:
        raise HTTPException(422, "Заполните название и ожидаемый результат")
    if STEP.search(title + " " + goal):
        raise HTTPException(409, "Рабочие поручения IT STEP ведутся в Jira")
    task_id = "studio-" + body.client_id
    room = office_room()
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    async with st.atomic():
        prior = await st.find(repo.RECEIPT, task_id)
        if prior and prior.get("fingerprint"):
            if prior["fingerprint"] != fingerprint:
                raise HTTPException(409, "Этот запрос уже обработан с другими данными")
            return {"task_id": prior["task_id"], "room": room, "created": False}
        if not prior and (existing := await selection.active_goal(body.project, title, goal)):
            await st.put(repo.RECEIPT, task_id, {"decision": "action", "task_id": existing, "at": st.clock(),
                                                 "fingerprint": fingerprint, "reason": "Повтор действующей цели"})
            return {"task_id": existing, "room": room, "created": False}
        description = title + " " + goal
        role = selection.direct_role(description)
        target, recipient, why = await selection.select_executor(body.project, role, description)
        row, created = await open_task(room=room, task_id=task_id, agent="office_dashboard", title=title,
                                      project=body.project, priority=body.priority, paths=None,
                                      auto_pickup=False, next_action=goal, responsible=target)
        if not created and (row["created_by"], row["title"], row["project"], row["priority"],
                            row["next_action"]) != ("office_dashboard", title, body.project, body.priority, goal):
            raise HTTPException(409, "Задача уже создана с другими данными. Проверьте очередь")
        if created and recipient:
            await selection.request_pickup(task_id, target, recipient)
        if not prior:
            await st.put(repo.RECEIPT, task_id, {"decision": "action", "task_id": task_id, "at": st.clock(),
                                                 "fingerprint": fingerprint, "role": role,
                                                 "reason": f"Прямое поручение · {body.project}. {why}"})
    return {"task_id": task_id, "room": room, "created": created}


router.add_api_route("/tasks/{room}/{task_id}", routes.get_task, methods=["GET"],
                     response_model=TaskCard)
for path, handler in (("/tasks/{room}/{task_id}/actions/{action}", actions.task_action),
                      ("/tasks/{room}/{task_id}/answer", actions.answer)):
    router.add_api_route(path, handler, methods=["POST"],
                         dependencies=[*WRITE, *actions.TASK_WRITE])
for path, handler in (("/guards/{key}", actions.set_guard),
                      ("/guards/{key}/rollback", actions.rollback_guard)):
    router.add_api_route(path, handler, methods=["POST"],
                         dependencies=[*WRITE, *actions.GUARD_WRITE])
