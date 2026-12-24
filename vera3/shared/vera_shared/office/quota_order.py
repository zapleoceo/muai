"""A card taken by its number or by a handoff: when the quota refuses, and whose order it does not stop.

An order is what the journal proves: the owner named this executor or passed the card on, Duet opened the card
for it, or Duet or DOT handed the card over from their own lease. Taking a card oneself is nobody's order."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_quota, pm_access
from vera_shared.office.batch_quota import REASONS, UNKNOWN
from vera_shared.office.batches import batch_mode
from vera_shared.room.lease_instances import LeaseIdentity
from vera_shared.room.personal import private_recipient
from vera_shared.voice_help.policy import (
    AGENT as VOICE_RELAY,  # passes on what the owner has said aloud
)

OVER_QUOTA = "over_quota"
OWNER, DUET, DOT = "владелец", "Duet", "DOT"
_DUET = "claude-duet"


@dataclass(frozen=True)
class Verdict:
    """refusal: the card stays where it is. note: what the journal says about a card taken without room for it."""
    refusal: str | None = None
    note: Mapping[str, Any] | None = None

    @property
    def text(self) -> str | None:
        if not self.note:
            return None
        if by := self.note["by"]:
            return f"Взята сверх остатка подписки, распорядился {by}. Причина: {self.note['why']}"
        return "Взята по номеру, остаток подписки не подтверждён"


async def named_card(s: AsyncSession, row: RoomTaskRow, agent: str, identity: LeaseIdentity | None,
                     *, ordered: str | None = None) -> Verdict:
    """Asked before the lease, under the locks of `take_turn` and `file_barrier.enter`.

    A session that names a card is refused if its numbers are known and too low. A request of the server or
    an executor of the Broker is automatic, so the numbers have to be proved as in the queue."""
    if batch_mode() != "on" or agent == VOICE_RELAY:
        return Verdict()
    ident = identity.instance_id if identity else None
    left = await batch_quota.cards_left(s, ident, (row.room, row.task_id)) if ident else UNKNOWN
    if left.cards:
        return Verdict()
    by = ordered or await _assigned_by(s, row, agent, identity)
    if not by and (left.why != "unknown" or pm_access.is_server(agent) or await _requested(s, row)):
        return Verdict(f"no_quota: {REASONS[left.why]}")
    return Verdict(note={"why": left.why, "by": by})


async def handed_by(s: AsyncSession, row: RoomTaskRow, proposal: Mapping[str, Any]) -> str | None:
    """Who passes the card on, if it is one of those who may order. Asked while the sender still holds it."""
    sender = row.lease_holder or ""
    if proposal.get("initiated_by") == "owner" or sender == VOICE_RELAY:
        return OWNER
    if private_recipient(sender, await _session(s, sender, row.holder_instance, row.holder_epoch)):
        return DUET if sender == _DUET else DOT
    return None


async def _session(s: AsyncSession, principal: str, instance_id: str | None, epoch: int | None) -> str | None:
    """The registered name, in the transaction of the caller: a second connection under a common lock may never come."""
    inst = await s.get(RoomLeaseInstanceRow, instance_id) if instance_id else None
    if inst is None or (inst.principal, inst.epoch) != (principal, epoch):
        return None
    return (inst.client_info or {}).get("session")


async def _assigned_by(s: AsyncSession, row: RoomTaskRow, agent: str, identity: LeaseIdentity | None) -> str | None:
    """The last one who named the executor of the card, if this is the executor."""
    if not row.responsible or row.responsible not in (
            agent, await _session(s, agent, identity.instance_id, identity.epoch) if identity else None):
        return None
    event = RoomTaskEventRow
    changed = event.data["after"]["responsible"].as_string()
    last = await s.scalar(select(event).where(
        event.room == row.room, event.task_id == row.task_id, or_(
            and_(event.kind == "metadata_updated", changed.is_not(None)), event.kind == "created"),
    ).order_by(event.id.desc()).limit(1))
    data = (last.data or {}) if last else {}
    if last is None or row.responsible != (data.get("after") or {}).get("responsible", data.get("assigned_to")):
        return None
    if last.source_kind == "human":
        return OWNER
    return DUET if last.agent == _DUET else None


async def _requested(s: AsyncSession, row: RoomTaskRow) -> bool:
    """The Office itself has asked for this card to be taken by its number (`console.inbox.delivery`)."""
    body = ConsoleStudioItemRow.body
    return await s.scalar(select(ConsoleStudioItemRow.id).where(
        ConsoleStudioItemRow.kind == "inbox_delivery", body["room"].as_string() == row.room,
        body["task"].as_string() == row.task_id, body["state"].as_string() == "sent").limit(1)) is not None
