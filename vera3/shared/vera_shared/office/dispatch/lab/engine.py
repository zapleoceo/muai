"""Durable inbox, independent checkpoints, and one-shot timers for the lab service."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.messages import add_message
from vera_shared.timeutil import utc_naive_now

from .assignment import Picker, assign, check_receipt, least_busy
from .requests import Classifier, fixture_topic, link_pending, receive
from .schema import ROOM, SERVICE, Decision, Position, require_fixture

SLA = timedelta(seconds=15)
BATCH_SIZE = 8


async def decide_one(
    *, pick: Picker = least_busy, classify: Classifier = fixture_topic, prefer_message: bool = False
) -> bool:
    """One commit for decision + assignment + wake. Checkpoint intentionally separate."""
    require_fixture()
    # Ascending source starts with created, descending starts with message.
    # Either order can use the other stream when the preferred one is empty.
    first = Decision.source.desc() if prefer_message else Decision.source.asc()
    async with get_session() as db:
        decision = await db.scalar(
            select(Decision)
            .where(Decision.decided.is_(None))
            .order_by(first, Decision.sid)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not decision:
            return False
        if decision.source == "created":
            await assign(db, decision, pick)
        else:
            await receive(db, decision, classify)
        now = utc_naive_now()
        decision.decided = now
        decision.late = (now - decision.arrived) > SLA
        if decision.late and decision.outcome != "excluded":
            await add_message(
                db,
                room=ROOM,
                from_agent=SERVICE,
                to_agent="fixture_pm",
                message_id=f"lab-late-{decision.source}-{decision.sid}",
                task_id=decision.task,
                body="Fixture decision exceeded 15 seconds",
            )
    return True


async def checkpoint() -> None:
    """Advance through visible, decided rows. No assumptions about adjacent sequence IDs."""
    require_fixture()
    async with get_session() as db:
        for pos in (
            await db.scalars(select(Position).order_by(Position.source).with_for_update())
        ).all():
            source = Decision.source == pos.source
            gap = await db.scalar(
                select(func.min(Decision.sid)).where(source, Decision.decided.is_(None))
            )
            available = select(func.max(Decision.sid)).where(source, Decision.decided.is_not(None))
            if gap is not None:
                available = available.where(Decision.sid < gap)
            pos.through = max(pos.through, await db.scalar(available) or 0)


async def drain(*, now: datetime | None = None) -> datetime | None:
    """Replay queued rows even below a checkpoint (late commit). Return the next timer."""
    require_fixture()
    while True:
        exhausted = False
        for turn in range(BATCH_SIZE):
            if not await decide_one(prefer_message=bool(turn % 2)):
                exhausted = True
                break
        # Never require an empty queue to persist progress or handle a deadline.
        await checkpoint()
        async with get_session() as db:
            created = await link_pending(db, now or utc_naive_now())
        async with get_session() as db:
            instant = now or utc_naive_now()
            claimed = (
                select(RoomTaskRow.task_id)
                .where(
                    RoomTaskRow.room == ROOM,
                    RoomTaskRow.task_id == Decision.task,
                    RoomTaskRow.lease_holder.is_not(None),
                )
                .exists()
            )
            checks = await db.scalars(
                select(Decision)
                .where(
                    Decision.receipt.in_(("waiting", "reminded")),
                    or_(Decision.due <= instant, claimed),
                )
                .order_by(Decision.due, Decision.sid)
                .with_for_update(skip_locked=True)
            )
            for item in checks:
                await check_receipt(db, item, instant)
            if exhausted and not created:
                return await db.scalar(select(func.min(Decision.due)))
        # Full batch or a generated card: continue even if NOTIFY was coalesced.
