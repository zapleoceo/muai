"""One rule for the common pool. Routing, claims, room_task_next, handoffs and offers all ask here."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import pool_evidence
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office import pm_access, pm_models
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room

# muai is the same project as vera, see inbox_project_key.
PROJECTS = frozenset({"office", "vera", "academy"})
_SAME = {"vera": ("vera", "muai")}
# Voice requests have their own intake and confirmation.
_VOICE = "help-"
_INCOMING = "vera-inbox-"
UNPROVEN = ("Не подтверждено, что сообщение относится к обычной работе проекта. Карточка закрыта для общего пула: "
            "обычная сессия не возьмёт её, в том числе повторно после потери аренды. "
            "Нужны сессия постоянного списка, допуск к проекту или назначение владельца.")
# Sessions with a known watcher. Everyone else can only join through the pool or a grant.
DIRECTORY = dict.fromkeys({
    "Acer_Vera", "Acer_Office", "Acer_AIbroker", "Acer_Veranda", "Acer_SIM", "Acer_VeraAudio", "Acer_Inbox",
    "Acer_Panel", "PM_Astra_Acer", *DISPATCHERS, "dot"}, "dot") | {"DOT": "codex", "PM_Astra_Cloud": "pm_astra_cloud"}


def in_directory(principal: str, label: str | None) -> bool:
    # A dot lease on a card addressed to DOT has always counted as its acceptance.
    return bool(label) and (DIRECTORY.get(label) == principal or (principal, label) == ("dot", "DOT"))


async def granted(db: AsyncSession, project: str | None) -> list[str]:
    """Every spelling of this project that has its own access policy."""
    key = inbox_project_key(project)
    names = dict.fromkeys(name for name in (project, key, *_SAME.get(key or "", ())) if name)
    return [name for name in names if await pm_access.configured(db, name)]


async def evidence(db: AsyncSession, project: str | None, task_id: str,
                   refs: Iterable[object] = (), texts: Iterable[str | None] = ()) -> dict[str, Any] | None:
    """Why the pool may take this card, or None. Checked again on every use.

    texts are the title and the next action: a link to a message there counts like a reference.
    Owner's decision of 2026-12-22: work messages are open too, but only with proof for each of them."""
    key = inbox_project_key(project)
    if key not in PROJECTS or task_id.startswith(_VOICE) or await granted(db, project):
        return None
    idents = await pool_evidence.linked(db, office_room(), task_id, refs, texts)
    if idents is None:
        return None
    events = {}
    for ident in sorted(idents):
        if not (proof := await pool_evidence.verified(db, ident, key)):
            return None
        events[str(ident)] = proof
    return {"project": key, "events": events}


async def card_evidence(db: AsyncSession, task: Task) -> dict[str, Any] | None:
    return await evidence(db, task.project, task.task_id, task.refs or (), (task.title, task.next_action))


def _incoming(task: Task) -> bool:
    return (task.room == office_room() and task.task_id.startswith(_INCOMING)
            and inbox_project_key(task.project) in PROJECTS)


async def unproven(db: AsyncSession, task: Task) -> bool:
    """An incoming card of a pool project that only its messages keep closed. A grant has its own rules."""
    return _incoming(task) and not await granted(db, task.project) and await card_evidence(db, task) is None


async def _guarded(db: AsyncSession, task: Task) -> bool:
    """An incoming card of a pool project or an open offer to a pool session. Others keep their claim rules."""
    if task.room != office_room() or pm_models.private_project(task.project):
        return False
    if _incoming(task):
        return True
    if not task.responsible:
        return False
    body = Item.body
    return any(ticket.get("pool") for ticket in await db.scalars(select(body).where(
        Item.kind == "inbox_delivery", body["room"].as_string() == task.room,
        body["task"].as_string() == task.task_id, body["state"].as_string() == "sent",
        body["target"].as_string() == task.responsible)))


async def _permits(db: AsyncSession, task: Task, inst: Instance | None, principal: str, label: str | None,
                   now: datetime) -> bool:
    if in_directory(principal, label) or (
            label and label == task.responsible and await pm_models.owner_assigned(db, task)):
        return True
    if grants := await granted(db, task.project):
        if not inst:
            return False
        for name in grants:
            if not await pm_access.can_execute(db, name, inst.instance_id, now, trusted=True):
                return False
        return True
    return await card_evidence(db, task) is not None


def _session(inst: Instance) -> str | None:
    return (inst.client_info or {}).get("session") or inst.label


async def permits(db: AsyncSession, task: Task, principal: str, session: str | None,
                  instance_id: str | None, now: datetime) -> bool:
    """The lease boundary. A registered instance answers with its own session name."""
    if not await _guarded(db, task):
        return True
    inst = await db.get(Instance, instance_id) if instance_id else None
    return await _permits(db, task, inst, principal, _session(inst) if inst else session, now)


async def screen(db: AsyncSession, task: Task, ranked: Sequence[str], now: datetime) -> Sequence[str]:
    """The same rule for a ranked list of instances before an offer."""
    if not await _guarded(db, task):
        return ranked
    allowed = []
    for ident in ranked:
        inst = await db.get(Instance, ident)
        if inst and await _permits(db, task, inst, inst.principal, _session(inst), now):
            allowed.append(ident)
    return tuple(allowed)
