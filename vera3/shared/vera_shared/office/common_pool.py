"""The common pool is open to every connected session. A device named in a card is the only exception."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office import device_route, fitness, pm_access, pm_owner_choice
from vera_shared.office.device_places import places
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.room.personal import is_personal, private_recipient

# muai is the same project as vera, see inbox_project_key.
_SAME = {"vera": ("vera", "muai")}
_VOICE = fitness.VOICE
# Sessions with a known watcher. Everyone else joins through the pool or a grant.
DIRECTORY = dict.fromkeys({
    "Acer_Vera", "Acer_Office", "Acer_AIbroker", "Acer_Veranda", "Acer_SIM", "Acer_VeraAudio", "Acer_Inbox",
    "Acer_Panel", "PM_Astra_Acer", *DISPATCHERS, "dot"}, "dot") | {"DOT": "codex", "PM_Astra_Cloud": "pm_astra_cloud"}


def in_directory(principal: str, label: str | None) -> bool:
    # DOT works under two accounts. Both count as DOT.
    return bool(label) and (DIRECTORY.get(label) == principal or (principal, label) == ("dot", "DOT"))


DEVICE = ("В карточке названо устройство. Общему пулу она не выдаётся, потому что его сессия может работать на другой "
          "машине. Её возьмёт своя сессия проекта, сессия на названном компьютере или назначенный владельцем исполнитель.")


def device_closed(*texts: str | None) -> bool:
    """A device in the text keeps the card with the project's own sessions."""
    return device_route.mentioned(*texts)


async def card_closed(db: AsyncSession, task: Task) -> bool:
    """The same for a card. Only the text of the request counts, see owner_text."""
    return device_route.mentioned(*await device_route.owner_text(db, task))


def _holds(task: Task, principal: str, label: str | None, instance_id: str | None, now: datetime) -> bool:
    # The session name is optional in a claim, so the instance counts as well.
    return bool(task.lease_holder == principal and task.lease_until and task.lease_until > now
                and (label and task.holder_session == label
                     or instance_id and task.holder_instance == instance_id))


async def device_refuses(db: AsyncSession, task: Task, principal: str, session: str | None,
                         instance_id: str | None, now: datetime, *, explicit: bool = False) -> bool:
    """Only the project's own or an assigned session takes a device card. A holder keeps a live lease.

    A session on the named computer takes it too. An explicit claim by task_id also takes a card that only mentions
    a device. A bound machine stays strict. A server executor or a caller without a registration gets nothing from it."""
    if task.room != office_room() or task.task_id.startswith(_VOICE):
        return False
    inst = await db.get(Instance, instance_id) if instance_id else None
    label = _session(inst) if inst else session
    # DOT passes by its name in any project, Duet in a personal card. What the card needs is still checked by fitness.
    if (in_directory(principal, label) or is_personal(task) and private_recipient(principal, label)
            or _holds(task, principal, label, instance_id, now)
            or label and label == task.responsible and await pm_owner_choice.owner_assigned(db, task)):
        return False
    if not await card_closed(db, task):
        return False
    if inst and (await own_executor(db, task.project, inst.instance_id, now) or await _same_computer(db, task, inst)):
        return False
    if not explicit or inst is None or pm_access.is_server(principal) or await device_route.requested_machine(db, task):
        return True
    # PM cards use the source brief rather than the Room device binding. A trusted request naming
    # an exact place of work must not fall through to the exception for a merely ambiguous mention.
    policy = await pm_owner_choice.policy_for(db, task)
    return bool(policy and policy.get("trusted") and device_route.devices(*await device_route.owner_text(db, task)))


async def _same_computer(db: AsyncSession, task: Task, inst: Instance) -> bool:
    """The passport of this registration names the computer of the card, or one of those that will do."""
    reg = await db.get(Reg, inst.instance_id)
    if not reg or reg.epoch != inst.epoch or reg.principal != inst.principal:
        return False
    computer = fitness.computer(reg)
    names, either = places(*await device_route.owner_text(db, task))
    return bool(computer) and computer in names and (either or len(names) == 1)


async def own_executor(db: AsyncSession, project: str | None, instance_id: str, now: datetime) -> bool:
    """The project's grant covers this session, under any spelling of the name. It ranks first, others follow."""
    key = inbox_project_key(project)
    for name in dict.fromkeys(name for name in (project, key, *_SAME.get(key or "", ())) if name):
        if await pm_access.can_execute(db, name, instance_id, now):
            return True
    return False


def evidence(project: str | None, task_id: str) -> dict[str, Any] | None:
    """Why the pool may take this card, or None for a voice card."""
    if task_id.startswith(_VOICE):
        return None
    return {"project": inbox_project_key(project)}


def _session(inst: Instance) -> str | None:
    return (inst.client_info or {}).get("session") or inst.label


async def screen(db: AsyncSession, task: Task, ranked: Sequence[str], now: datetime) -> Sequence[str]:
    """The device rule for a ranked list of instances before an offer."""
    allowed = []
    for ident in ranked:
        inst = await db.get(Instance, ident)
        if not inst or not await device_refuses(db, task, inst.principal, None, ident, now):
            allowed.append(ident)
    return tuple(allowed)
