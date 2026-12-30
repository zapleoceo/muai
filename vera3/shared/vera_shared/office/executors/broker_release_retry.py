"""Deliver an unassigned release request when the configured integrator returns."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_ci_github import ci_state, full_ci
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_direct_review import direct_review, ready
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_release import (
    MAX_NOTE,
    RELEASE_CI,
    owner_allowed,
    owner_live,
    release_body,
    release_owner,
)
from vera_shared.office.executors.broker_release_queue import QUEUED, needs_rework
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key
from vera_shared.room import release_queue
from vera_shared.room.ci_hand_in import HandIn, wait_reason
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_block, snooze_until
from vera_shared.room.personal import addressee, is_personal
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
UNASSIGNED = release_queue.QUEUE_MARK + release_queue.NOBODY
RETRIED = "release_retried"


@dataclass(frozen=True)
class _Release:
    task_id: str
    fence: int
    queue_id: int
    wait_id: int
    submission_id: int
    sender: str
    url: str
    check: CiCheck
    hand_in: HandIn
    direct: bool = False


async def _pending(s: AsyncSession, row: RoomTaskRow) -> _Release | None:
    if (not release_queue.queued(row) or not (row.waiting_reason or "").startswith(UNASSIGNED)
            or row.waiting_decision_owner or row.pending_handoff_to or row.recovery_hold or is_personal(row)):
        return None
    until = await snooze_until(s, row.room, row.task_id)
    if ((until and until > utc_naive_now()) or (await owner_block(s, row)).active
            or await attestation_for(s, row.room, row.task_id)):
        return None
    if direct := await direct_review(s, row, queued=True):
        return _Release(row.task_id, row.fencing_token, direct.queue_id, direct.review_id,
                        direct.release_id, direct.sender, direct.url, direct.check, direct.hand_in, True)
    event = RoomTaskEventRow
    latest = select(func.max(event.id)).where(
        event.room == row.room, event.task_id == row.task_id,
        or_(event.kind.in_(("waiting", "released")),
            and_(event.kind == "metadata_updated", event.data["action"].as_string() == QUEUED)),
    ).group_by(event.kind)
    history = {found.kind: found for found in await s.scalars(select(event).where(event.id.in_(latest)))}
    queued, wait, submission = (history.get(kind) for kind in ("metadata_updated", "waiting", "released"))
    if (queued is None or wait is None or submission is None or not submission.id < wait.id < queued.id
            or queued.source_kind != SERVICE or queued.text != row.waiting_reason
            or wait.fencing_token != row.fencing_token or not (sender := submission.agent)
            or not sender.startswith(BROKER_PREFIX) or sender != wait.agent):
        return None
    receipt, queued_data = wait.data or {}, queued.data or {}
    if not (receipt.get("ci") and receipt.get("hand_in") and queued_data.get("owner") is None):
        return None
    check, hand_in = CiCheck(**receipt["ci"]), HandIn(**receipt["hand_in"])
    url = queued_data.get("pr")
    if (not isinstance(url, str) or access_key(hand_in.project) != access_key(row.project or "")
            or full_ci(hand_in.project, url, check.head_sha) != check or wait.text != wait_reason(check)):
        return None
    return _Release(row.task_id, row.fencing_token, queued.id, wait.id, submission.id, sender, url, check, hand_in)


async def _deliver(candidate: _Release, owner: str) -> None:
    async with get_session() as s:
        await hold_policy(s, exclusive=False)
        row = await _locked(s, ACCESS_ROOM, candidate.task_id)
        if (row is None or await _pending(s, row) != candidate or release_owner() != owner
                or not await owner_allowed(s, owner, candidate.hand_in.project) or not await owner_live(s, owner)):
            return
        if await needs_rework(s, row):
            return  # RemarkWatch returns the card on its next pass
        message_id = f"office-release:{candidate.hand_in.run_id}"
        notice = ". ".join(filter(None, (
            RELEASE_CI if candidate.check.repo == "muai" else None, candidate.hand_in.notice))) or None
        body = release_body(row.task_id, candidate.url, candidate.check.head_sha, notice)
        recipient = addressee(owner)
        previous = await s.scalar(select(RoomMessageRow).where(
            RoomMessageRow.room == row.room, RoomMessageRow.message_id == message_id))
        if previous is None:
            await add_message(s, room=row.room, message_id=message_id, from_agent=candidate.sender,
                              to_agent=recipient, task_id=row.task_id, status="request", body=body)
        elif (previous.from_agent, previous.to_agent, previous.task_id, previous.status, previous.body) != (
                candidate.sender, recipient, row.task_id, "request", body):
            return  # An uncertain earlier send cannot be redirected or repeated.
        now = utc_naive_now()
        row.waiting_until = release_queue.due_at(owner, now)
        row.waiting_reason = release_queue.reason(owner, candidate.url)
        row.updated_at = now
        row.note = f"Запрос на выпуск отправлен {owner}. {row.note or ''}"[:MAX_NOTE]
        await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", source_kind=SERVICE,
                           fencing_token=row.fencing_token, text=row.waiting_reason,
                           data={"action": RETRIED, "owner": owner, "pr": candidate.url,
                                 "sha": candidate.check.head_sha, "due": row.waiting_until.isoformat()})
        await s.commit()


async def retry_releases(client: httpx.AsyncClient) -> None:
    owner = release_owner()
    if owner is None:
        return
    task = RoomTaskRow
    async with get_session() as s:
        if not await owner_live(s, owner):
            return
        keys = list(await s.scalars(select(task.task_id).where(
            task.room == ACCESS_ROOM, task.status == "blocked", task.lease_holder.is_(None),
            task.waiting_reason.startswith(UNASSIGNED, autoescape=True)).order_by(task.waiting_until)))
    for key in keys:
        try:
            async with get_session() as s:
                row = await s.get(task, (ACCESS_ROOM, key))
                candidate = await _pending(s, row) if row is not None else None
                if candidate is None or not await owner_allowed(s, owner, candidate.hand_in.project):
                    continue
            if candidate.direct:
                if not await ready(client, candidate.check):
                    continue
            elif (await ci_state(client, candidate.check, exact_pr=True)).outcome != "green":
                continue
            await _deliver(candidate, owner)
        except Exception as exc:  # A failed lookup must not stall the CI watch or another card.
            log.warning("retry of release for %s: %s", key, type(exc).__name__)
