"""Owner-only, exact connector assignments. Never rewrite transport credentials."""
from __future__ import annotations

import json
from hashlib import sha256

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_hub import HubUpstreamRow as Upstream
from vera_shared.hub import agent_access as access
from vera_shared.hub.access_log import note_access
from vera_shared.hub.status import connector_view
from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.employee_roles import ROLES
from vera_shared.office.agents.repository import latest_defs
from vera_shared.redact_view import redact_view

from dashboard.console import agent_prompts, connectors
from dashboard.console.actions import require_same_origin
from dashboard.console.studio_team import state as st
from dashboard.console.vera.hub_catalog import visible_in_personal_hub
from dashboard.source_registry import BY_KEY

router = APIRouter(prefix="/agents/connectors")
_LOCAL = {
    **{"tool:vera:" + key: row[0] for key, row in CATALOG.items()},
    **{"role:vera:" + key: row[0] for key, row in ROLES.items()},
    "tool:sniffer:sniffer": "SnifferBot",
}
#: Проверка кода отключена (docs/office-qa.md): роль и её инструмент не показываем, пока у них нет выданного доступа.
_RETIRED = ("role:vera:otk", "tool:vera:otk")
_SOURCES = {key: BY_KEY[key].title for key in connectors._MODELS}
_SOURCES.update({"listener": "Listener", "whatsapp": "WhatsApp", "zalo": "Zalo"})


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    subject_id: str = Field(min_length=1, max_length=128)
    connector_id: str = Field(min_length=1, max_length=64)
    grant: bool
    expected_rev: int = Field(ge=0, lt=2**53)


async def _remote() -> tuple[dict[str, str], list[str]]:
    """Агенты Sniffer. Сбой записан в журнал (`agent_prompts._listed`), экран получает `unavailable`."""
    try:
        rows = await agent_prompts._listed("sniffer")
    except Exception:  # noqa: BLE001 — записан в журнал; без Sniffer доступ всё равно можно отозвать
        return {}, ["sniffer"]
    return {"tool:sniffer:" + row["id"]: row["name"] for row in rows}, []


async def _subjects(db: AsyncSession, remote: dict) -> dict[str, str]:
    people = {"persona:" + row.agent_def_id: row.name for row in await latest_defs(db, "vera")
              if row.active and row.agent_def_id not in {"sim", "veranda"}}
    return {**remote, **_LOCAL, **people}


async def _inventory(db: AsyncSession, *, lock: bool = False) -> dict[str, Upstream]:
    query = select(Upstream).where(Upstream.project.not_in(("sim", "veranda"))).order_by(Upstream.id)
    if lock:
        query = query.with_for_update(read=True)
    rows = await db.scalars(query)
    return {f"{row.project}/{row.slug}": row for row in rows if visible_in_personal_hub(row.project, row.slug)}


def _connector(row: Upstream) -> dict:
    view = connector_view(row)
    reason = access.delegation_block(row)
    return {"id": view["id"], "title": redact_view(view["title"]), "enabled": view["enabled"],
            "state": "needs_setup" if reason else view["state"], "reason": reason}


def _subject(key: str, label: str, docs: dict, inventory: dict[str, Upstream]) -> dict:
    direct, inherited = access.grants(key, docs, inventory)
    parent = access.role_subject(key)
    # Include the parent, current role membership and target generations so a
    # stale screen cannot grant access to a replaced server or a different team.
    stamp = [key, docs.get(key, {}).get("rev", 0), parent, docs.get(parent, {}).get("rev", 0),
             access.role_members(key), [(k, access.binding(row)) for k, row in inventory.items()]]
    rev = int.from_bytes(sha256(json.dumps(stamp).encode()).digest()[:6], "big")
    return {"id": key, "label": redact_view(label), "rev": rev, "allow": sorted(direct | inherited),
            "direct": sorted(direct), "inherited": sorted(inherited),
            "parent": parent, "connector_reader": not key.startswith("tool:vera:")
            or key.removeprefix("tool:vera:") in {"search", "agent-loop", "draft", "translate"}}


@router.get("")
async def catalogue(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    remote, unavailable = await _remote()
    async with st._use() as db:
        subjects = await _subjects(db, remote)
        inventory = await _inventory(db)
        # An unavailable provider must not prevent revoking a previous grant.
        remote_ids = await db.scalars(select(Item.id).where(
            Item.kind == access.KIND, Item.id.startswith("tool:sniffer:")))
        docs = await access.documents_for(db, [*subjects, *remote_ids])
        for key, doc in docs.items():
            if key.startswith("tool:sniffer:") and doc.get("allow"):
                subjects.setdefault(key, key.removeprefix("tool:sniffer:"))
    entries = [_connector(row) for row in inventory.values()]
    entries.extend({"id": "source:" + key, "title": title, "enabled": False, "state": "needs_setup",
                    "reason": "Это источник входящих. Для вызова агентом нужен отдельный инструмент MCP."}
                   for key, title in _SOURCES.items())
    return {"connectors": entries, "unavailable": unavailable,
            "subjects": [_subject(k, label, docs, inventory) for k, label in subjects.items()
                         if k not in _RETIRED or docs.get(k, {}).get("allow")]}


def _change(subject: str, connector: str, grant: bool, doc: dict, row: Upstream) -> dict:
    allow = dict(doc.get("allow", {}))
    members = dict(doc.get("members", {}))
    deny = set(doc.get("deny", []))
    if grant:
        if reason := access.delegation_block(row):
            raise HTTPException(409, reason)
        if not row.enabled or _connector(row)["state"] in ("off", "no_secret"):
            raise HTTPException(409, "Сначала настройте и включите коннектор.")
        deny.discard(connector)
        allow[connector] = access.binding(row)
        if subject.startswith("role:vera:"):
            members[connector] = access.role_members(subject)
    else:
        allow.pop(connector, None)
        members.pop(connector, None)
        if access.role_subject(subject):
            deny.add(connector)
    return {"allow": allow, "members": members, "deny": sorted(deny)}


@router.post("", dependencies=[Depends(require_same_origin)])
async def change_connector(body: Change, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    subject, connector = body.subject_id, body.connector_id
    remote = {}
    if body.grant and subject.startswith("tool:sniffer:") and subject not in _LOCAL:
        remote, unavailable = await _remote()
        if unavailable:
            raise HTTPException(503, "Не удалось проверить агента Sniffer.")
    async with st.atomic(), st._use() as db:
        subjects = await _subjects(db, remote)
        keys = [subject, access.role_subject(subject) or subject]
        docs = await access.documents_for(db, keys)
        if subject not in subjects:
            if body.grant or subject not in docs or not subject.startswith("tool:sniffer:"):
                raise HTTPException(404, "Агент не найден.")
            subjects[subject] = subject
        inventory = await _inventory(db, lock=True)
        current = _subject(subject, subjects[subject], docs, inventory)
        if body.expected_rev != current["rev"]:
            raise HTTPException(409, "Доступ или список коннекторов изменился. Обновите страницу.")
        if connector.startswith("source:") and connector[7:] in _SOURCES:
            raise HTTPException(409, "Нужна настройка исполняемого коннектора.")
        if connector not in inventory:
            raise HTTPException(404, "Коннектор не найден.")
        if body.grant == (connector in current["allow"]):
            return {"subject": current}
        doc = docs.get(subject, {})
        data = _change(subject, connector, body.grant, doc, inventory[connector])
        docs[subject] = await st.edit(access.KIND, subject, doc.get("rev", 0), data)
        saved = _subject(subject, subjects[subject], docs, inventory)
        await note_access(db, subject, subjects[subject], current["allow"], saved["allow"])
        return {"subject": saved}
