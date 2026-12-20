"""Persistent Office display merges. Source records and access controls stay in their original domains."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models import ProjectMembershipRow as Member
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_hub import HubUpstreamRow as Hub
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND, inbox_project_key
from vera_shared.office.intake_common import office_room

from dashboard.console.areas import Area
from dashboard.console.project_catalog import Group
from dashboard.console.studio_team import state

PROFILE = "office_project_profile"
MERGED = "office_project_merge"


class CreateProject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    key: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,23}$")
    label: str = Field(min_length=1, max_length=80)
    area: Area


class PreviewTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(min_length=1, max_length=64)
    target: str | None = Field(default=None, min_length=1, max_length=64)


class ConfirmTransfer(PreviewTransfer):
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


async def display_groups(base: dict[str, Group]) -> dict[str, Group]:
    """Merge snapshots already contain every preceding alias. A → B → C has no depth limit."""
    groups = dict(base)
    for doc in await state.rows(PROFILE):
        key = doc["id"]
        group = groups.get(key, Group(key, key, ""))
        groups[key] = replace(group, label=doc.get("label", group.label), area=doc["area"],
                              description=doc.get("description", group.description))
    transfers = await state.rows(MERGED)
    retired = {doc["id"] for doc in transfers}
    for doc in transfers:
        target = doc["target"]
        if target and target not in retired:
            group = groups.get(target, Group(target, doc["target_label"], "", doc["target_area"]))
            aliases = dict.fromkeys((*group.aliases, doc["id"], *doc["aliases"]))
            groups[target] = replace(group, aliases=tuple(aliases))
    return {key: group for key, group in groups.items() if key not in retired}


async def create_profile(body: CreateProject, catalog: dict[str, Group]) -> dict:
    label = body.label.strip()
    if not label or not label.isprintable() or inbox_project_key(body.key) != body.key:
        raise HTTPException(422, "Проверьте ключ и название проекта")
    taken = {name.casefold() for g in catalog.values() for name in (g.key, g.label, *g.aliases)}
    if (body.key in taken or label.casefold() in taken or await state.find(MERGED, body.key)
            or await state.find(PROFILE, body.key)):
        raise HTTPException(409, "Ключ или название уже использовались. Выберите другие.")
    await state.edit(PROFILE, body.key, 0, {"label": label, "area": body.area, "description": ""})
    return {"key": body.key}


async def _counts(db, group: Group) -> dict[str, int]:
    keys = (group.key, *group.aliases)
    room = office_room()

    def belongs(column):
        return func.lower(func.trim(column)).in_(keys)

    async def count(model, column, *extra):
        return await db.scalar(select(func.count()).select_from(model).where(belongs(column), *extra))

    members = dict((await db.execute(select(Member.kind, func.count()).where(
        belongs(Member.project)).group_by(Member.kind))).all())
    grants = await db.scalar(select(func.count(func.distinct(Grant.project))).where(
        Grant.room == room, belongs(Grant.project)))
    return {
        "tasks": await count(Task, Task.project, Task.room == room),
        "events": await count(Event, Event.project),
        "chats": members.pop("chat", 0), "contacts": members.pop("person", 0),
        "accounts": members.pop("account", 0) + sum(members.values()),
        "documents": await count(Doc, Doc.body["project"].as_string()),
        "rules": await count(Doc, Doc.id, Doc.kind == PROJECT_RULES_KIND,
                             func.trim(Doc.body["text"].as_string()) != ""),
        "aliases": len(group.aliases),
        "access": grants + await count(Workspace, Workspace.project_key, Workspace.room == room),
        "upstreams": await count(Hub, Hub.project),
    }


async def transfer_preview(body: PreviewTransfer, catalog: dict[str, Group]) -> dict:
    if body.source == body.target:
        raise HTTPException(422, "Выберите другой проект")
    source = catalog.get(body.source)
    target = catalog.get(body.target) if body.target else None
    if not source or body.target and not target:
        raise HTTPException(404, "Проект уже удалён или отсутствует в справочнике")
    async with state._use() as db:
        counts = await _counts(db, source)
    blockers = []
    if not target and any(counts.values()):
        blockers.append("Есть связи. Выберите проект, которому они перейдут в Пульте.")
    result = {"source": source.key, "target": body.target, "counts": counts, "blockers": blockers}
    # Bind confirmation to the exact preview, both profiles and their effective display aliases.
    snapshots = [(asdict(group), await state.find(PROFILE, group.key)) for group in (source, target) if group]
    token = hashlib.sha256(json.dumps([result, snapshots], sort_keys=True).encode()).hexdigest()
    return {**result, "token": token}


async def transfer_profile(body: ConfirmTransfer, catalog: dict[str, Group]) -> dict:
    result = await transfer_preview(body, catalog)
    if body.token != result["token"]:
        raise HTTPException(409, "Состав связей или проекты изменились. Повторите просмотр.")
    if result["blockers"]:
        raise HTTPException(409, result["blockers"][0])
    source = catalog[body.source]
    target = catalog.get(body.target) if body.target else None
    # One document is the entire commit. A saved profile remains available in the archive.
    await state.put(MERGED, source.key, {
        "target": body.target, "aliases": list(source.aliases), "label": source.label,
        "description": source.description, "area": source.area, "at": state.clock(),
        "target_label": target.label if target else None, "target_area": target.area if target else None,
        "counts": result["counts"], "token": body.token,
    })
    return {"source": source.key, "target": body.target, "counts": result["counts"]}
