"""Typed adapters for existing console operations. No transport or session fields in tool input."""
from __future__ import annotations

from hashlib import sha256
from typing import Literal

from pydantic import Field, field_validator
from vera_shared.office.intake_common import office_room
from vera_shared.room.task_fields import PROJECT_RE
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import routes, studio_tasks
from dashboard.console.areas import Area
from dashboard.console.department import documents
from dashboard.console.queue_filter import canonical_project
from dashboard.console.queue_view import queue_view, task_journal
from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.plans import Form
from dashboard.tasks_repo import EVENTS_LIMIT

# Office listener recognises this namespace without relying on the editable title or goal.
_CLIENT_PREFIX = "de9a477e"
TASK_PREFIX = "studio-" + _CLIENT_PREFIX
STEP_PREVIEW = 400  # the list shows the start of a long next step, office.task has all of it
EVENTS = 10          # journal lines of a card by default; earlier ones are read with `before_id`


class Queue(Form):
    tab: Literal["active", "me", "work", "done"] = "active"
    area: Area | None = None
    project: str | None = None

    @field_validator("project")
    @classmethod
    def check_project(cls, value: str | None) -> str | None:
        # An invalid name is a refusal, not an empty queue (vera, Vera and muai are one project).
        if value is not None and canonical_project(value) is None:
            raise ValueError("Недопустимое имя проекта")
        return value


class Task(Form):
    task_id: str = Field(min_length=1)
    room: str = Field(default_factory=office_room, min_length=1)
    events: int = Field(default=EVENTS, ge=1, le=EVENTS_LIMIT, description="Сколько записей журнала вернуть")
    before_id: int | None = Field(default=None, ge=1, description="Вернуть записи раньше этой: id первой из уже полученных")


class CreateTask(Form):
    title: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    goal: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    project: str = Field(pattern=PROJECT_RE.pattern)
    priority: int = Field(ge=0, le=3)

    @field_validator("title", "goal")
    @classmethod
    def check_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Укажите название и ожидаемый результат")
        return value.strip()


class Sla(Form):
    days: int = Field(default=7, ge=1, le=90)


class ReadDocument(Form):
    id: documents.DocumentID


class SaveDocument(documents.Edit):
    id: documents.DocumentID


async def queue(tab: str, area: Area | None, project: str | None) -> st.Row:
    data = await queue_view(tab, area=area, project=project, ignore_project_case=True)
    view = data.model_dump(mode="json", include={
        "tab": True, "counts": True, "generated_at": True,
        "items": {"__all__": {"room", "task_id", "title", "project", "priority", "state",
                              "responsible", "progress_text", "next_step", "asks_owner"}},
    })
    for item in view["items"]:
        step = item["next_step"] or ""
        if len(step) > STEP_PREVIEW:
            # The digest marks an edit of the hidden part, or the hour would look unchanged.
            item |= {"next_step": step[:STEP_PREVIEW].rstrip() + "…", "next_step_chars": len(step),
                     "next_step_digest": sha256(step.encode()).hexdigest()[:16]}
    return view


async def task(room: str, task_id: str, events: int, before_id: int | None) -> st.Row:
    card = await routes.get_task(room, task_id)
    view = card.model_dump(mode="json", exclude={
        "actions": True,
        "item": {"holder": {"session", "account"}},
        "events": True,
    })
    page, total = await task_journal(room, task_id, events, before_id)
    return {**view, "events": [e.model_dump(mode="json", exclude={"data"}) for e in page], "events_total": total}


async def create_task(*, request_id: str, **kwargs: object) -> st.Row:
    ident = _CLIENT_PREFIX + sha256(request_id.encode()).hexdigest()[:24]
    return await studio_tasks.create_office_task(
        studio_tasks.NewTask.model_validate({**kwargs, "client_id": ident})
    )


async def list_documents(document_ids: list[str] | None) -> list[st.Row]:
    rows = await documents.documents() if document_ids is None else await documents.context(document_ids)
    return [{k: row[k] for k in ("id", "title", "rev", "at")} for row in rows]


async def read_document(id: str) -> st.Row:
    return (await documents.context([id]))[0]


async def save_document(id: str, request_id: str, **kwargs: object) -> st.Row:
    return await documents.write(id, documents.Edit.model_validate(kwargs), request_id)
