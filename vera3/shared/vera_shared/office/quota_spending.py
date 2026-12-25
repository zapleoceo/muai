"""Cards whose cost the last measurement of a subscription does not show yet, and who spent it (docs/office-batches.md).

A lease in hand, a lease that ran out after the measurement, and what the journal shows as worked on after it:
finished, returned, cancelled, passed on or taken over after a silent end. A release clears the holder of the card, the journal keeps it.
The runs of the broker come from its own reservations, so a run whose lease is over is counted as well."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_reservations import CardKey, load_in
from vera_shared.room.task_status import FINAL_STATUSES

#: who starts to hold a card, and what only its holder writes
STARTS = ("claimed", "rebind", "handoff_accept")
WORK = (*STARTS, "progress", "heartbeat", "waiting", "question", "released", "done", "lease_expired")
_ENDS = ("released", "done", "cancelled", "lease_expired", "recovered")


@dataclass(frozen=True)
class Spent:
    """One card of one holder. No provider and address: nobody knows whose subscription it was."""
    principal: str
    provider: str | None = None
    address: str | None = None


async def broker_runs(s: AsyncSession, first: CardKey, since: datetime) -> list[Spent]:
    """first: the card that is asked about, its own reservation is not counted against it."""
    load = await load_in(s, since)
    return [Spent(who) for who in (*(who for card, who in load.cards.items() if card != first),
                                   *(who for who, _ in load.finished))]


async def session_cards(s: AsyncSession, since: datetime) -> list[Spent]:
    """since: with its own offset, a session reports in any. A card counts once for each of its holders."""
    task, at = RoomTaskRow, since.astimezone(UTC).replace(tzinfo=None)
    held = {(room, task_id, instance): (agent, epoch) for room, task_id, agent, instance, epoch in await s.execute(
        select(task.room, task.task_id, task.lease_holder, task.holder_instance, task.holder_epoch).where(
            task.lease_until > at, task.lease_holder.is_not(None), task.status.not_in(FINAL_STATUSES)))}
    found = {**await _worked_on(s, at), **held}
    found = {key: value for key, value in found.items() if not value[0].startswith(BROKER_PREFIX)}
    row = OfficeExecutorRow
    passports = {ident: (epoch, provider, address) for ident, epoch, provider, address in await s.execute(
        select(row.executor_id, row.epoch, row.account_provider, row.account_label).where(
            row.executor_id.in_({instance for _, _, instance in found if instance})))}
    cards = []
    for (_, _, instance), (agent, epoch) in found.items():
        known, provider, address = passports.get(instance, (None, None, None))
        # a passport of another epoch says nothing about this card: the session may have changed its account
        cards.append(Spent(agent, provider, address) if known is not None and known == epoch else Spent(agent))
    return cards


async def _worked_on(s: AsyncSession, at: datetime) -> dict[tuple[str, str, str | None], tuple[str, int | None]]:
    """Room, card and instance with the principal and the epoch, None where the journal does not tell the epoch."""
    start, work, task = RoomTaskEventRow, aliased(RoomTaskEventRow), RoomTaskRow
    worked = exists().where(
        work.at > at, work.room == start.room, work.task_id == start.task_id,
        work.fencing_token == start.fencing_token, or_(work.kind.in_(WORK), and_(
            # somebody else may cancel a card that has long been back in the queue
            work.kind == "cancelled", work.data["prior_status"].as_string() != "open"),
            # a card without a holder, for one a parked one, had nobody at work
            and_(_requeued(work), work.data["previous_holder"].as_string().is_not(None))))
    found: dict[tuple[str, str, str | None], tuple[str, int | None]] = {}
    for condition in (worked, _taken_over(start, at)):  # apart, each one finds its own index
        rows = await s.execute(select(
            start.room, start.task_id, start.agent, start.data, start.fencing_token,
            task.fencing_token, task.holder_instance, task.holder_epoch).join(
            task, and_(task.room == start.room, task.task_id == start.task_id)).where(
            start.kind.in_(STARTS), condition))
        for room, task_id, agent, data, fence, current, instance, epoch in rows:
            data = data or {}
            # an accepted offer without a batch names its holder only as the executor
            named = data.get("instance_id") or data.get("to_instance") or data.get("executor_id")
            same = fence == current and instance is not None
            key = (room, task_id, instance if same else named)
            found[key] = agent or "", epoch if same else data.get("epoch") or found.get(key, ("", None))[1]
    return found


def _requeued(event: Any) -> Any:
    """The watchdog has put the card back: its wait, its lease or its event is over. The fence stays that of the holder."""
    return and_(event.kind == "watchdog_action", event.data["action"].as_string() == "pm_requeue")


def _taken_over(start: Any, at: datetime) -> Any:
    """The next holder came after the measurement, and nothing says that this one had stopped before it.
    A reconnect of the same session is not another holder."""
    after, between, end = (aliased(RoomTaskEventRow) for _ in range(3))
    return exists().where(
        after.at > at, after.kind.in_(("claimed", "handoff_accept")), after.room == start.room,
        after.task_id == start.task_id, after.fencing_token > start.fencing_token,
        ~exists().where(
            between.room == start.room, between.task_id == start.task_id, between.kind.in_(STARTS),
            between.fencing_token > start.fencing_token, between.fencing_token < after.fencing_token),
        ~exists().where(
            end.room == start.room, end.task_id == start.task_id, or_(end.kind.in_(_ENDS), _requeued(end)),
            end.fencing_token == start.fencing_token, end.at <= at))
