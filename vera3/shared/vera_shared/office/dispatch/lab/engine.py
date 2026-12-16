"""Durable inbox, independent checkpoints, and one-shot timers for the lab service."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.room.messages import add_message
from vera_shared.timeutil import utc_naive_now

from .assignment import Picker, assign, check_receipt, least_busy
from .requests import Classifier, fixture_topic, link_pending, receive
from .schema import ROOM, SERVICE, Decision, Position, require_fixture

SLA = timedelta(seconds=15)


async def decide_one(*, pick: Picker = least_busy, classify: Classifier = fixture_topic) -> bool:
    """One commit for decision + assignment + wake. Checkpoint intentionally separate."""
    require_fixture()
    async with get_session() as db:
        decision = await db.scalar(
            select(Decision)
            .where(Decision.decided.is_(None))
            .order_by(Decision.source, Decision.sid)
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
        while await decide_one():
            pass
        await checkpoint()
        async with get_session() as db:
            if await link_pending(db, now or utc_naive_now()):
                continue
        async with get_session() as db:
            checks = await db.scalars(
                select(Decision)
                .where(Decision.receipt.in_(("waiting", "reminded")))
                .order_by(Decision.sid)
                .with_for_update(skip_locked=True)
            )
            for item in checks:
                await check_receipt(db, item, now or utc_naive_now())
            return await db.scalar(select(func.min(Decision.due)))
