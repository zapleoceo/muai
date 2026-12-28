"""Checks before a card is issued, the wait text for private cards and the proof of a deliberate lease."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.contracts import Row
from vera_shared.office import fitness, pm_executor_profiles, pm_owner_choice
from vera_shared.office.pm_admission import reserved_for_pm
from vera_shared.office.pm_recovery import recover as recover_wait
from vera_shared.room import personal
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


async def _safe(db: AsyncSession, task: Task, *, known_intake_wait: bool = False) -> bool:
    now = utc_naive_now()
    due = bool(task.auto_pickup and task.waiting_until and task.waiting_until <= now
               and not task.waiting_decision_owner)
    if (
        task.status != "open"
        or task.lease_holder
        or task.pending_handoff_to
        or (task.waiting_reason and not known_intake_wait and not due)
        or (task.waiting_until and not due)
        or task.waiting_decision_owner
        or task.recovery_hold
        or _unconfirmed_voice(task.refs)
        or await attestation_for(db, task.room, task.task_id)
    ):
        return False
    if (await reserved_for_pm(db, task, now) or await check_new_lease(db, task, now, agent="vera", via="next")
            or await under_review(db, task)):
        return False
    deps = set(task.depends_on)
    if deps:
        done = await db.scalars(
            select(Task.task_id).where(
                Task.room == task.room, Task.task_id.in_(deps), Task.status == "done"
            )
        )
        if set(done) != deps:
            return False
    if due:
        if await pm_owner_choice.owner_assigned(db, task) or any(
                isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ()):
            return False
        label = (await attention_map(db, [task], now))[task.room, task.task_id]
        return bool(await recover_wait(db, task, label, now))
    return True


async def _lease_proof(db: AsyncSession, task: Task) -> Row:
    """The card was taken on purpose, by its number or by the owner's choice. What the holder lacks stays on record."""
    lacking = await fitness.missing(db, task.holder_instance, await fitness.card_needs(db, task))
    return {"via": "lease", **({"unproven": lacking.names} if lacking else {})}


async def _private_wait(db: AsyncSession, now: datetime) -> str:
    known = await pm_executor_profiles.profiles(db, now, unknown=True)
    if not any(personal.private_recipient(principal, name) for principal, name, _ in known.values()):
        return "Личные и семейные карточки берут только Дуэт и DOT. Сейчас их нет на связи."
    return ("Личные и семейные карточки берут только Дуэт и DOT. Они на связи, но заняты, на паузе "
            "или не слушают Room.")
