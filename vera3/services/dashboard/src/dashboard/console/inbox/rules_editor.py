"""Keep the common editor and the per-project rule history in separate documents."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.delivery import selection
from vera_shared.inbox.policy import AGENT_RULES_KIND
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND, inbox_project_key
from vera_shared.office.intake_common import office_room
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.projects.rules import PROJECTS as MEMORY_PROJECTS

from dashboard.console.inbox import dispatch
from dashboard.console.prompt_feedback import note_edit
from dashboard.console.studio_team import state

COMMON_KIND, COMMON_KEY = "inbox", "rules"
LABELS = {**selection.PROJECTS, "itstep": "IT STEP", "personal": "Личное", "family": "Семья", "news": "Новости"}


def rules_document(project: str | None, agent: str | None = None) -> tuple[str, str]:
    if agent is not None:
        if project is not None or not isinstance(agent, str) or not (role := project_key_or_none(agent)):
            raise HTTPException(422, "Укажите одного агента или один проект")
        return AGENT_RULES_KIND, role
    if project is None or project == "":
        return COMMON_KIND, COMMON_KEY
    if (key := inbox_project_key(project)) is None:
        raise HTTPException(422, "Неизвестный ключ проекта")
    return PROJECT_RULES_KIND, key


async def read_rules(doc: tuple[str, str]) -> str:
    if doc == (COMMON_KIND, COMMON_KEY):
        return await dispatch.owner_rules()
    row = await state.find(*doc)
    return row["text"] if row else ""


async def _edit(doc: tuple[str, str], text: str | None) -> None:
    async with state.atomic():
        current = await read_rules(doc)
        common = doc == (COMMON_KIND, COMMON_KEY)
        if common:
            changed = await (dispatch.revert_owner_rules() if text is None else dispatch.set_owner_rules(text))
            fresh = changed["text"]
        else:
            if text is None:
                row = await state.find(*doc)
                fresh = row.get("previous") if row else None
                if not isinstance(fresh, str):
                    raise HTTPException(409, "Прежних правил нет")
            else:
                fresh = text
            if fresh != current:
                await state.put(*doc, {"text": fresh, "previous": current})
        if fresh != current:
            project = doc[1] if doc[0] == PROJECT_RULES_KIND else None
            agent = doc[1] if doc[0] == AGENT_RULES_KIND else "dispatcher"
            kind = "common_rule" if common else "project_rule" if project else "agent_rule"
            await note_edit(kind, project=project, agent=agent, text=fresh, revert=text is None)


async def save_rules(doc: tuple[str, str], text: str) -> None:
    await _edit(doc, text)


async def revert_rules_document(doc: tuple[str, str]) -> None:
    await _edit(doc, None)


async def rule_projects() -> list[dict[str, str]]:
    async with state._use() as session:
        names = await session.scalars(select(RoomTaskRow.project).where(
            RoomTaskRow.room == office_room(), RoomTaskRow.project.is_not(None),
        ).distinct())
        labels = {key: LABELS.get(key, name) for name in names if (key := inbox_project_key(name))}
    for name in (*MEMORY_PROJECTS, *selection.PROJECTS):
        if key := inbox_project_key(name):
            labels.setdefault(key, LABELS.get(key, name))
    for row in await state.rows(PROJECT_RULES_KIND):
        key = row["id"]
        labels.setdefault(key, LABELS.get(key, key))
    return [{"key": key, "label": label} for key, label in sorted(labels.items(), key=lambda item: item[1].casefold())]
