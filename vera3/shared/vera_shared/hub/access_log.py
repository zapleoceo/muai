"""Журнал прав хаба: кто, кому и когда открыл или закрыл доступ. Строки `mcp_audit`, запись вместе с правкой."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.hub.names import access_level
from vera_shared.journal import audit
from vera_shared.pult_bridge import ACTOR

KIND = "hub_access"
OWNER = "owner"


async def _note(s: AsyncSession, action: str, subject: str, name: str, before: dict, after: dict, by: str | None) -> None:
    ident = subject.removeprefix("client:")
    await audit.record(s, client=by or ACTOR.get() or OWNER, tool=action, args={"subject": subject, "name": name},
                       kind=KIND, target_id=int(ident) if ident.isdecimal() else None, before=before, after=after)


async def _with_changes(s: AsyncSession, old: Iterable[str], new: Iterable[str], actor: str) -> dict:
    """Права и что они значат сейчас. Перечень сохраняется: позже коннектор могут добавить, переименовать или удалить."""
    rows = await s.execute(select(HubUpstreamRow.project, HubUpstreamRow.slug, HubUpstreamRow.title)
                           .order_by(HubUpstreamRow.id))
    levels = [(f"{project}/{slug}", title) for project, slug, title in rows]
    return {"allow": sorted(set(new)), "changes": [
        {"id": key, "title": title or key, "was": was, "level": level} for key, title in levels
        if (was := access_level(old, key, actor=actor)) != (level := access_level(new, key, actor=actor))]}


async def note_access(s: AsyncSession, subject: str, name: str, before: Iterable[str], after: Iterable[str],
                      by: str | None = None) -> None:
    """Без `by` автор — агент, вызвавший Пульт, иначе владелец. Права без изменений не пишутся."""
    old, new = sorted(set(before)), sorted(set(after))
    if old != new:
        await _note(s, "access", subject, name, {"allow": old}, await _with_changes(s, old, new, name), by)


async def note_event(s: AsyncSession, action: str, client_id: int, name: str, allow: Iterable[str] = (),
                     by: str | None = None) -> None:
    """`created`, `enabled`, `disabled`, `token`. Сам токен сюда не передаётся."""
    await _note(s, action, f"client:{client_id}", name, {}, await _with_changes(s, (), allow, name) if allow else {}, by)


async def recent(limit: int) -> list[McpAuditRow]:
    async with get_session() as s:
        return list(await s.scalars(select(McpAuditRow).where(McpAuditRow.target_kind == KIND)
                                    .order_by(McpAuditRow.id.desc()).limit(limit)))
