"""Logical agent grants, independent of the credentials used for transport."""
from __future__ import annotations

from urllib.parse import unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_hub import HubUpstreamRow as Upstream
from vera_shared.hub import google, wiki
from vera_shared.hub.status import connector_state
from vera_shared.llm.employee_roles import ROLE_BY_TOOL

KIND = "agent_connector_access"


def delegation_block(row: Upstream) -> str:
    """Personal gateways only accept their own named principals, even under an alias."""
    try:
        path = unquote(urlsplit(row.url or "").path).rstrip("/")
    except ValueError:
        return "Проверьте настройку адреса коннектора."
    if path in (google.HUB_PATH, telegram_duet.HUB_PATH, wiki.HUB_PATH) or (
        row.project == "personal" and row.slug in ("google", "telegram")
    ) or (row.project, row.slug) == (wiki.PROJECT, wiki.UPSTREAM):
        return "Этот личный коннектор доступен только Дуэту и DOT."
    return ""


def role_subject(subject_id: str) -> str | None:
    """A Studio persona or remote agent never inherits a role by matching a name."""
    if subject_id.startswith("tool:vera:"):
        role = ROLE_BY_TOOL.get(subject_id.removeprefix("tool:vera:"))
        if role:
            return "role:vera:" + role
    return None


def role_members(subject_id: str) -> list[str]:
    return sorted("tool:vera:" + tool for tool, role in ROLE_BY_TOOL.items()
                  if subject_id == "role:vera:" + role)


def binding(row: Upstream) -> list[int]:
    return [row.id, row.access_generation]


def grants(subject_id: str, documents: dict, inventory: dict[str, Upstream]) -> tuple[set[str], set[str]]:
    """Return exact assignments and inherited rights, pinned to the approved upstream."""
    own = documents.get(subject_id, {})
    parent = documents.get(role_subject(subject_id), {})

    def matches(key: str, ref: list) -> bool:
        return key in inventory and ref == binding(inventory[key])

    direct = {key for key, ref in own.get("allow", {}).items() if matches(key, ref)}
    inherited = {key for key, ref in parent.get("allow", {}).items()
                 if key not in own.get("deny", []) and matches(key, ref)
                 and subject_id in parent.get("members", {}).get(key, [])}
    return direct, inherited


async def documents_for(db: AsyncSession, subjects: list[str]) -> dict:
    rows = await db.execute(select(Item.id, Item.body).where(Item.kind == KIND, Item.id.in_(subjects)))
    return dict(rows.all())


async def allowed_connectors(subject_id: str) -> list[str]:
    """Re-read for every request. Never convert a project name or a wildcard to a grant."""
    async with get_session() as db:
        docs = await documents_for(db, [subject_id, role_subject(subject_id) or subject_id])
        ids = {ref[0] for doc in docs.values() for ref in doc.get("allow", {}).values()}
        if not ids:
            return []
        rows = await db.scalars(select(Upstream).where(Upstream.id.in_(ids), Upstream.enabled.is_(True)))
        inventory = {f"{row.project}/{row.slug}": row for row in rows
                     if row.project not in {"sim", "veranda"} and not delegation_block(row)
                     and connector_state(row)[0] in ("ok", "down")}
        direct, inherited = grants(subject_id, docs, inventory)
        return sorted(direct | inherited)


async def connector_allowed(subject_id: str, connector_id: str) -> bool:
    """An ACL match is necessary, never sufficient for a tool call or a side effect."""
    return connector_id in await allowed_connectors(subject_id)
