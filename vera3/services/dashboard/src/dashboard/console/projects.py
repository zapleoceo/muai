"""Owner's project directory. Display categories never grant access to project data."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_prompts import DEFAULT_PROJECT, DEFAULT_PROMPTS
from vera_shared.inbox.project_rules import (
    PROJECT_RULES_KIND,
    PROJECT_RULES_MAX_CHARS,
    inbox_project_key,
)
from vera_shared.office.intake_common import office_room
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import actions
from dashboard.console.areas import Area, load_rules
from dashboard.console.inbox import rules_editor
from dashboard.console.project_catalog import BY_KEY, GROUPS, Group
from dashboard.console.project_transfers import (
    PROFILE,
    ConfirmTransfer,
    CreateProject,
    PreviewTransfer,
    create_profile,
    display_groups,
    transfer_preview,
    transfer_profile,
)
from dashboard.console.studio_team import state

router = APIRouter(prefix="/office-projects")


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    area: Area
    description: str = Field(max_length=MAX_TEXT_CHARS)
    rules: str = Field(max_length=PROJECT_RULES_MAX_CHARS)
    expected_rules: str = Field(max_length=PROJECT_RULES_MAX_CHARS)
    rev: int = Field(ge=0)


async def project_index() -> tuple[dict[str, str], dict[str, str]]:
    """All display names and keys, including old tags. No model or project prompt content."""
    catalog = await display_groups(BY_KEY)
    groups = {alias: g.key for g in catalog.values() for alias in (g.key, *g.aliases)}
    return {name: catalog[key].area for name, key in groups.items()}, groups


async def _catalog() -> dict[str, Group]:
    result = dict(BY_KEY)
    aliases = {name for group in GROUPS for name in group.aliases}
    rules = load_rules()
    for item in await rules_editor.rule_projects():
        key = item["key"]
        if key not in result and key not in aliases:
            area = "work" if rules.is_work_project(key) else "personal"
            result[key] = Group(key, item["label"], "", area)
    return await display_groups(result)


async def _counts() -> dict[str, int]:
    async with get_session() as db:
        rows = await db.execute(select(Task.project, func.count()).where(
            Task.room == office_room(), Task.status.not_in(FINAL_STATUSES)).group_by(Task.project))
        counts: dict[str, int] = {}
        for name, count in rows:
            key = (name or "").strip().casefold()
            counts[key] = counts.get(key, 0) + count
        return counts


@router.get("")
async def directory(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    catalog = await _catalog()
    profiles = {row["id"]: row for row in await state.rows(PROFILE)}
    instructions = {row["id"]: row["text"] for row in await state.rows(PROJECT_RULES_KIND)}
    counts = await _counts()
    items = []
    for key, group in catalog.items():
        doc = profiles.get(key, {})
        keys = [key, *group.aliases]
        scopes = dict.fromkeys(k for name in keys if (k := inbox_project_key(name))
                               and (k == key or name in counts or k in instructions))
        items.append({"key": key, "label": group.label, "can_transfer": True, "aliases": list(group.aliases),
                      "area": doc.get("area", group.area), "description": doc.get("description", group.description),
                      "rev": doc.get("rev", 0), "active": sum(counts.get(k, 0) for k in keys),
                      "rules": {k: instructions.get(k, "") for k in scopes}})
    return {"projects": items, "default_rule": DEFAULT_PROJECT, "default_rules": DEFAULT_PROMPTS}


@router.post("/create", dependencies=[Depends(actions.require_same_origin)])
async def add_project(body: CreateProject) -> dict:
    async with state.atomic():
        return await create_profile(body, await _catalog())


@router.post("/preview", dependencies=[Depends(actions.require_same_origin)])
async def preview_project(body: PreviewTransfer) -> dict:
    return await transfer_preview(body, await _catalog())


@router.post("/transfer", dependencies=[Depends(actions.require_same_origin)])
async def transfer_project(body: ConfirmTransfer) -> dict:
    async with state.atomic():
        return await transfer_profile(body, await _catalog())


@router.put("/{key}", dependencies=[Depends(actions.require_same_origin)])
async def update_project(key: str, scope: str, body: Change) -> dict:
    async with state.atomic():
        group = (await _catalog()).get(key)
        if not group or scope not in {inbox_project_key(k) for k in (key, *group.aliases)}:
            raise HTTPException(404, "Неизвестный проект или область правил")
        doc = rules_editor.rules_document(scope)
        if await rules_editor.read_rules(doc) != body.expected_rules:
            raise HTTPException(409, "Правила изменились. Скопируйте правки и обновите страницу.")
        profile = await state.edit(PROFILE, key, body.rev, {
            "label": group.label, "area": body.area, "description": body.description.strip(),
        })
        await rules_editor.save_rules(doc, body.rules.strip())
    return {"rev": profile["rev"], "description": profile["description"], "area": body.area,
            "rules": body.rules.strip()}
