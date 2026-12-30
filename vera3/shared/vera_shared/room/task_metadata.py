"""Lease-free correction of task coordination fields by the existing dot actor."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office.pm_owner_choice import CHOOSING, ISSUED, owner_assigned, policy_for
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room.owner_block import (
    folded_pauses,
    last_events,
    pause_slots,
    snooze_event,
    snooze_of,
)
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import REPOS, SHA, latest, system_repo
from vera_shared.room.review_guard import VERIFICATION_SLOT, verification_after
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import clean_responsible
from vera_shared.room.task_lease import _unconfirmed_voice
from vera_shared.room.task_view import task_dict
from vera_shared.room.tasks import TaskBusy, TaskNotFound, _locked
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


async def _verification(db, row, revision, now, next_action):
    if (row.status != "open" or not row.auto_pickup or row.recovery_hold
            or row.waiting_until or row.waiting_reason or row.waiting_decision_owner
            or is_personal(row) or _unconfirmed_voice(row.refs) or await owner_assigned(db, row)):
        raise TaskBusy("verification requires an unheld, eligible PM card")
    key = (row.room, row.task_id)
    marks = (await last_events(db, [key], {**pause_slots(), "snooze": snooze_event()})).get(key, {})
    if any(folded_pauses(marks).values()) or snooze_of(marks.get("snooze")):
        raise TaskBusy("verification cannot override pause")
    if await db.scalar(select(RoomTaskQuestionRow.qid).where(
            RoomTaskQuestionRow.room == row.room, RoomTaskQuestionRow.task_id == row.task_id,
            RoomTaskQuestionRow.status.in_(("open", "answered"))).limit(1)):
        raise TaskBusy("verification cannot override questions")
    for dependency in row.depends_on or []:
        task = await db.get(RoomTaskRow, (row.room, dependency))
        if not task or task.status != "done":
            raise TaskBusy("verification cannot override dependency")
    event = await latest(db, row)
    if not event or event.id != revision or event.kind not in ("qa_passed", "qa_deployed"):
        raise TaskBusy("verification needs an accepted exact QA revision")
    if await db.scalar(select(RoomTaskEventRow.id).where(
            RoomTaskEventRow.room == row.room, RoomTaskEventRow.task_id == row.task_id,
            RoomTaskEventRow.kind == "review", RoomTaskEventRow.id > event.id).limit(1)):
        raise TaskBusy("verification cannot override a new manual review")
    if await db.scalar(select(verification_after(event.id, row.room, row.task_id))):
        raise TaskBusy("verification already requested")
    data = event.data or {}
    repo, pr, sha = data.get("repo"), data.get("pr"), data.get("sha")
    legacy = event.kind == "qa_passed" and "ci_attempt" not in data
    if (data.get("project") != row.project or repo not in REPOS
            or (system_repo(row.project) and repo != system_repo(row.project))
            or event.source_kind not in ("agent", "service")
            or type(pr) is not int or pr <= 0 or not SHA.fullmatch(str(sha or ""))
            or not data.get("review") or not (data.get("reviewer") or data.get("reviewed_by"))
            or data.get("ci_status") != "success"
            or type(data.get("ci")) is not int or data["ci"] <= 0
            or (not legacy and (type(data.get("ci_attempt")) is not int or data["ci_attempt"] <= 0))
            or not all(SHA.fullmatch(str(data.get(k) or "")) for k in ("base", "tree"))):
        raise TaskBusy("verification requires canonical QA proof")
    snapshot = await db.get(Snapshot, (repo, pr))
    facts = snapshot.facts or {} if snapshot else {}
    deploy, tip = facts.get("deploy_run"), facts.get("tip")
    if (not snapshot or not snapshot.checked or snapshot.attempted > snapshot.checked
            or snapshot.checked < event.at
            or not now - timedelta(minutes=15) <= snapshot.checked <= now
            or facts.get("sha") != sha or facts.get("state") != "merged"
            or facts.get("release") != "deployed" or type(deploy) is not int or deploy <= 0
            or not SHA.fullmatch(str(tip or ""))):
        raise TaskBusy("verification requires fresh exact deployed GitHub proof")
    recovered = {}
    if legacy:
        # A later run attempt or a package with another tree cannot attest to the original check.
        if (facts.get("landed_tree") != data["tree"] or facts.get("ci") != "success"
                or type(facts.get("ci_run")) is not int or facts["ci_run"] != data["ci"]
                or type(facts.get("ci_attempt")) is not int or facts["ci_attempt"] != 1):
            raise TaskBusy("verification requires an exact first CI attempt for legacy QA")
        recovered = {"ci_attempt": 1, "ci_attempt_source": "deployed_snapshot",
                     "ci_run": facts["ci_run"], "landed_tree": facts["landed_tree"]}
    policy = await policy_for(db, row)
    if (not policy or "access_required" not in policy or policy.get("manual")
            or policy.get("stage") not in (CHOOSING, ISSUED)
            or not next_action or not next_action.strip()):
        raise TaskBusy("verification needs an existing PM policy and an explicit read-only goal")
    item = await db.get(ConsoleStudioItemRow, ("office_pm", row.task_id))
    item.body = {**item.body, "responsible": "PM",
                 "executor_principal": None, "executor_instance": None,
                 "executor_epoch": None, "executor_model": None, "executor_reason": None,
                 "post_release_verification_goal": next_action}
    return {"qa_revision": str(revision), "repo": repo, "pr": pr, "sha": sha,
            "deploy_run": deploy, **recovered}


async def correct_metadata(*, room: str, task_id: str, agent: str,
                           expected_updated_at: str, reason: str,
                           responsible: str | None = None,
                           next_action: str | None = None,
                           verification_from_revision: int | None = None) -> dict[str, Any]:
    if agent != "dot":
        raise TaskBusy("metadata correction is reserved for the existing dot actor")
    if verification_from_revision is not None:
        if responsible != "PM" or not next_action:
            raise ValueError("verification requires responsible PM and read-only next_action")
        next_action = ("Только фактическая проверка уже выпущенного результата; "
                       "код, новый PR и повторный выпуск не выполнять. " + next_action)
    if responsible is None and next_action is None:
        raise ValueError("pass responsible or next_action")
    if next_action is not None and len(next_action) > MAX_TEXT_CHARS:
        raise ValueError(f"next_action must be at most {MAX_TEXT_CHARS} chars")
    if not reason.strip() or len(reason) > MAX_TEXT_CHARS:
        raise ValueError(f"reason must be 1..{MAX_TEXT_CHARS} chars")
    clean_resp = clean_responsible(responsible) if responsible is not None else None
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None:
            raise TaskNotFound(room, task_id)
        now = utc_naive_now()
        if (row.status not in ("open", "blocked") or row.owner is not None
                or row.pending_handoff_to is not None
                or (row.lease_holder and row.lease_until and row.lease_until > now)):
            raise TaskBusy("task is not eligible for metadata-only correction")
        question = (await s.execute(select(RoomTaskQuestionRow.qid).where(
            RoomTaskQuestionRow.room == room, RoomTaskQuestionRow.task_id == task_id,
            RoomTaskQuestionRow.status == "open").limit(1))).first()
        last_state = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.room == room, RoomTaskEventRow.task_id == task_id,
            RoomTaskEventRow.kind.in_(("paused", "review", "resumed")))
            .order_by(RoomTaskEventRow.id.desc()).limit(1))).scalar_one_or_none()
        if (question or last_state == "paused"
                or (last_state == "review" and verification_from_revision is None)
                or await attestation_for(s, room, task_id)):
            raise TaskBusy("task is held for owner review or attestation")
        before = {"responsible": row.responsible, "next_action": row.next_action}
        after = {"responsible": clean_resp if responsible is not None else row.responsible,
                 "next_action": next_action if next_action is not None else row.next_action}
        if before == after and verification_from_revision is None:
            return {"task": task_dict(row), "changed": False}
        if row.updated_at.isoformat() != expected_updated_at:
            raise TaskBusy("task changed since metadata was read")
        proof = (await _verification(s, row, verification_from_revision, now, next_action)
                 if verification_from_revision is not None else None)
        row.responsible, row.next_action = after["responsible"], after["next_action"]
        row.updated_at = now
        await record_event(s, room=room, task_id=task_id, kind="metadata_updated",
                           agent=agent, text=reason.strip(),
                           data={"before": before, "after": after,
                                 **({VERIFICATION_SLOT: proof} if proof else {})},
                           source_kind="agent" if proof else None)
        await s.refresh(row)
        return {"task": task_dict(row), "changed": True}
