"""One rule for the common pool. Routing, claims, room_task_next, handoffs and offers all ask here."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office import card_sources, device_route, pm_access, pm_models
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room

# muai is the same project as vera, see inbox_project_key.
PROJECTS = frozenset({"office", "vera", "academy"})
_SAME = {"vera": ("vera", "muai")}
# Voice requests have their own intake and confirmation. Incoming messages are not open yet.
_VOICE = "help-"
# The server leases a card only to hand it over. The recipient is checked when it accepts.
_SERVER = "vera"
# Sessions with a known watcher. Everyone else can only join through the pool or a grant.
DIRECTORY = dict.fromkeys({
    "Acer_Vera", "Acer_Office", "Acer_AIbroker", "Acer_Veranda", "Acer_SIM", "Acer_VeraAudio", "Acer_Inbox",
    "Acer_Panel", "PM_Astra_Acer", *DISPATCHERS, "dot"}, "dot") | {"DOT": "codex", "PM_Astra_Cloud": "pm_astra_cloud"}


def in_directory(principal: str, label: str | None) -> bool:
    # A dot lease on a card addressed to DOT has always counted as its acceptance.
    return bool(label) and (DIRECTORY.get(label) == principal or (principal, label) == ("dot", "DOT"))


DEVICE = ("В карточке названо устройство. Общему пулу она не выдаётся, потому что его сессия может работать на другой "
          "машине. Её возьмёт своя сессия проекта из постоянного списка или исполнитель, которого назначит владелец.")


async def device_closed(db: AsyncSession, project: str | None, *texts: str | None) -> bool:
    """A device in the text keeps a pool project's card with its own sessions. A grant has its own rules."""
    return (inbox_project_key(project) in PROJECTS and device_route.mentioned(*texts)
            and not await granted(db, project))


async def card_closed(db: AsyncSession, task: Task) -> bool:
    """The same for a card. Only the text of the request counts, see owner_text."""
    return (inbox_project_key(task.project) in PROJECTS
            and await device_closed(db, task.project, *await device_route.owner_text(db, task)))


def holds(task: Task, principal: str, label: str | None, instance_id: str | None, now: datetime) -> bool:
    # The session name is optional in a claim, so the instance counts as well.
    return bool(task.lease_holder == principal and task.lease_until and task.lease_until > now
                and (label and task.holder_session == label
                     or instance_id and task.holder_instance == instance_id))


async def device_refuses(db: AsyncSession, task: Task, principal: str, session: str | None,
                         instance_id: str | None, now: datetime) -> bool:
    """Only the project's own or an assigned session takes a device card. A holder keeps a live lease."""
    if task.room != office_room() or task.task_id.startswith(_VOICE):
        return False
    inst = await db.get(Instance, instance_id) if instance_id else None
    label = _session(inst) if inst else session
    if (in_directory(principal, label) or holds(task, principal, label, instance_id, now)
            or label and label == task.responsible and await pm_models.owner_assigned(db, task)):
        return False
    return await card_closed(db, task)


INCOMING = ("В карточке есть входящее сообщение без подтверждения источника. Общему пулу она не выдаётся. Её возьмёт своя "
            "сессия проекта из постоянного списка, исполнитель с допуском или тот, кого назначит владелец.")


async def message_closed(db: AsyncSession, task: Task) -> bool:
    """An unproven message closes a card for the pool with or without an open offer.

    Incoming cards are closed in every project, other cards in the projects of the pool. Private projects have
    a stricter rule of their own, see refusal."""
    if (task.room != office_room() or task.task_id.startswith(_VOICE) or pm_models.private_project(task.project)):
        return False
    return (task.task_id.startswith(card_sources.INCOMING) or inbox_project_key(task.project) in PROJECTS
            and await card_sources.unproven_message(db, task.room, task.task_id))


async def granted(db: AsyncSession, project: str | None) -> list[str]:
    """Every spelling of this project that has its own access policy."""
    key = inbox_project_key(project)
    names = dict.fromkeys(name for name in (project, key, *_SAME.get(key or "", ())) if name)
    return [name for name in names if await pm_access.configured(db, name)]


async def evidence(db: AsyncSession, project: str | None, task_id: str) -> dict[str, Any] | None:
    """Why the pool may take this card, or None. Checked again on every use."""
    key = inbox_project_key(project)
    if (key not in PROJECTS or task_id.startswith(_VOICE) or await granted(db, project)
            or await card_sources.unproven_message(db, office_room(), task_id)):
        return None
    return {"project": key}


async def _guarded(db: AsyncSession, task: Task) -> bool:
    """An open offer to a pool session or an unproven message. Other cards keep their previous claim rules."""
    if task.room != office_room() or pm_models.private_project(task.project):
        return False
    if await message_closed(db, task):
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
    return await evidence(db, task.project, task.task_id) is not None


def _session(inst: Instance) -> str | None:
    return (inst.client_info or {}).get("session") or inst.label


async def permits(db: AsyncSession, task: Task, principal: str, session: str | None,
                  instance_id: str | None, now: datetime, *, chosen: bool = False) -> bool:
    """The lease boundary. A registered instance answers with its own session name."""
    if not await _guarded(db, task):
        return True
    inst = await db.get(Instance, instance_id) if instance_id else None
    label = _session(inst) if inst else session
    # The owner's choice, the server's own lease and a lease taken before the message arrived stay valid.
    if ((chosen or principal == _SERVER or holds(task, principal, label, instance_id, now))
            and await message_closed(db, task)):
        return True
    return await _permits(db, task, inst, principal, label, now)


async def screen(db: AsyncSession, task: Task, ranked: Sequence[str], now: datetime) -> Sequence[str]:
    """The same rule for a ranked list of instances before an offer."""
    guarded = await _guarded(db, task)
    allowed = []
    for ident in ranked:
        inst = await db.get(Instance, ident)
        if inst and await device_refuses(db, task, inst.principal, None, ident, now):
            continue
        if not guarded or inst and await _permits(db, task, inst, inst.principal, _session(inst), now):
            allowed.append(ident)
    return tuple(allowed)
