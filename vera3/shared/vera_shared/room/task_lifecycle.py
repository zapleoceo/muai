"""Жизненный цикл аренды задачи: захват (`claim`), правка под арендой (`update`),
освобождение (`release`)."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import file_barrier, fitness, pm_models, quota_order
from vera_shared.office.batch_claims import BATCH, batch_id, keep_waiting, not_its_turn
from vera_shared.office.batches import Card, batch_mode, clean_files, new_files
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.executors.broker_reservations import take_turn
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room import ci_hand_in, estimate
from vera_shared.room.ci_hand_in import HandIn
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.claim_gate import answered_questions, check_new_lease
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.jira_only import JiraOnly, is_jira_only, require_not_jira_only
from vera_shared.room.late_renewal import regain
from vera_shared.room.lease_instances import resolve_instance
from vera_shared.room.office_report import owner_result_text
from vera_shared.room.owner_block import OwnerBlock, owner_block
from vera_shared.room.personal import is_personal
from vera_shared.room.privacy import initial_mark
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import check_changes
from vera_shared.room.task_lease import (
    _unconfirmed_voice,
    apply_claim,
    claim_event,
    clear_holder_wait,
    ended_wait,
    held_row,
    renewal_note,
    require_instance_if_canary,
)
from vera_shared.room.task_status import FINAL_STATUSES, OPEN, RELEASE_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.room.task_view import task_dict
from vera_shared.room.transitions import (
    HANDOFF,
    LEASE,
    By,
    drop_lease,
    move,
    return_to_queue,
)
from vera_shared.room.wait_link import awaited_ci
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


async def claim(*, room: str, task_id: str, agent: str, lease_seconds: int,
                title: str | None = None, paths: list[str] | None = None,
                session: str | None = None, account: str | None = None,
                instance: str | None = None, takeover: bool = False,
                estimate_hours: float | str | None = None,
                ) -> dict[str, Any]:
    try:
        async with get_session() as s:
            await take_turn(s)
            await file_barrier.enter(s)
            identity = await resolve_instance(s, agent, instance)
            require_instance_if_canary(agent, identity)
            row = await _locked(s, room, task_id)
            # время — после блокировки строки: ожидание лока могло длиться дольше аренды
            now = utc_naive_now()
            if row is None:
                require_not_jira_only(task_id=task_id)
                row = RoomTaskRow(room=room, task_id=task_id, title=title, created_by=agent,
                                  status="open", fencing_token=0, paths=paths or [],
                                  personal=await initial_mark(s, None, task_id, None))
                s.add(row)
                await record_event(s, room=room, task_id=task_id, kind="created",
                                   agent=agent, text=title)
            elif row.status in FINAL_STATUSES:
                raise TaskBusy(f"task {task_id!r} is {row.status}; open a new task_id")
            attested = bool(row is not None and await attestation_for(s, room, task_id))
            if (row is not None and _unconfirmed_voice(row.refs)
                    and not (attested and agent == "dot"
                             and title is None and paths is None)):
                raise TaskBusy("unconfirmed voice source awaits owner answer")
            if attested and (agent != "dot" or title is not None or paths is not None):
                raise TaskBusy("attested task may only be claimed by dot without edits")
            await regain(s, row, agent, identity)
            own_live = bool(row.lease_holder == agent and row.lease_until
                            and row.lease_until > now)
            if not own_live and (refusal := await check_new_lease(
                    s, row, now, agent=agent, via="claim")) is not None:
                raise TaskBusy(refusal.message)
            new_binding = (not own_live or row.holder_instance != (identity.instance_id if identity else None)
                           or session and session != row.holder_session)
            if new_binding and (reason := await pm_models.refusal(
                    s, row, now, agent, session, identity, explicit=True)):
                raise TaskBusy(reason)
            taker = file_barrier.Taker(agent, identity.instance_id if identity else None, session)
            if batch_mode() != "off" and (card := _new_work(row, paths, own_live=own_live)) and (
                    reason := await file_barrier.refusal(s, row, taker, via="claim", card=card)):
                raise TaskBusy(reason)
            quota = quota_order.Verdict()
            renews = own_live and (not takeover or row.holder_instance == taker.instance_id)
            # a holder that comes back after its term goes on, a takeover from another instance is a new holder
            if not renews and not taker.holds(row):
                quota = await quota_order.named_card(s, row, agent, identity)
            if quota.refusal:
                raise TaskBusy(quota.refusal)
            warning = (await fitness.claim_warning(s, row, identity.instance_id if identity else None)
                       if new_binding else None)
            answered = await answered_questions(s, row)
            prev_instance, prev_fence = row.holder_instance, row.fencing_token
            previous_until = row.lease_until
            renewal = renewal_note(row, now, session=session, account=account)
            outcome = apply_claim(row, agent=agent, now=now, lease_seconds=lease_seconds,
                                  session=session, account=account, identity=identity,
                                  takeover=takeover)
            if outcome in ("heartbeat", "renewed") and previous_until:
                from vera_shared.room.qa_release import preserve_review_lease
                await preserve_review_lease(s, row, previous_until)
            if title is not None:
                row.title = title
            if paths is not None:
                row.paths = paths
            estimated = {} if attested else estimate.record(row, estimate_hours)
            events: list[tuple[str, dict[str, Any] | None]]
            if outcome == "heartbeat":
                events = [("metadata_updated", {"metadata_changed": True, **estimated} if estimated else None),
                          ("heartbeat", renewal)]
            else:
                data = _claim_data(outcome, prev_instance, row, answered)
                if (outcome != "claimed" and batch_mode() == "on"
                        and (batch := await batch_id(s, room, task_id, prev_fence))):
                    data = {**(data or {}), BATCH: batch}  # a reconnect does not break up the batch
                events = [(claim_event(outcome), {**(data or {}), **estimated,
                                                  **({"warning": warning} if warning else {}),
                                                  **({quota_order.OVER_QUOTA: quota.note} if quota.note else {})})]
            for kind, data in events:
                if data or outcome != "heartbeat":
                    await record_event(s, room=room, task_id=task_id, kind=kind, agent=agent,
                                       session=row.holder_session, account=row.holder_account,
                                       fencing_token=row.fencing_token, data=data or None, text=quota.text)
            await keep_waiting(s, row, now)
            await s.flush()  # an empty renewal writes no event, so nothing else flushes it
            await s.refresh(row)
            return {**task_dict(row), **({"answered_questions": answered} if answered else {}),
                    **({"warning": warning} if warning else {}),
                    **estimate.hint_field(estimate.claim_hint(row, estimate_hours, estimated))}
    except IntegrityError:
        raise TaskBusy(f"task {task_id!r} was created concurrently; retry the claim"
                       ) from None


def _new_work(row: RoomTaskRow, paths: list[str] | None, *, own_live: bool) -> Card | None:
    """What the barrier has to check. A live lease of the caller is always renewed, only files that the
    call adds to it are new work. With an empty list the files the card named before are checked."""
    card, named = Card.of(row), clean_files(paths)
    if own_live:
        added = new_files(named, card.files)
        return replace(card, files=added) if added else None
    return replace(card, files=named) if named else card


def _claim_data(outcome: str, prev_instance: str | None, row: RoomTaskRow,
               answered: list[dict[str, Any]]) -> dict[str, Any] | None:
    if outcome in ("rebind", "takeover", "renewed"):
        return {"mode": outcome, "from_instance": prev_instance,
                "to_instance": row.holder_instance, "epoch": row.holder_epoch,
                **({"answered_qids": [a["qid"] for a in answered]} if answered else {})}
    # The session name is optional in a claim, so the journal keeps the instance as well.
    data: dict[str, Any] = {"answered_qids": [a["qid"] for a in answered]} if answered else {}
    if row.holder_instance:
        data["instance_id"] = row.holder_instance
    return data or None


async def update(*, room: str, task_id: str, agent: str, fencing_token: int,
                 status: str | None = None, note: str | None = None,
                 extend_seconds: int | None = None, next_action: str | None = None,
                 priority: int | None = None, refs: list[dict[str, Any]] | None = None,
                 project: str | None = None, depends_on: list[str] | None = None,
                 auto_pickup: bool | None = None,
                 responsible: str | None = None, instance: str | None = None) -> dict[str, Any]:
    check_changes(task_id, status=status, priority=priority, refs=refs, project=project, depends_on=depends_on,
                  responsible=responsible)
    async with get_session() as s:
        if project is not None:
            await file_barrier.enter(s)
        row = await held_row(s, room, task_id, agent, fencing_token, instance, text=note)
        return await update_held(
            s, row, status=status, note=note, extend_seconds=extend_seconds, next_action=next_action,
            priority=priority, refs=refs, project=project, depends_on=depends_on,
            auto_pickup=auto_pickup, responsible=responsible)


async def update_held(s: AsyncSession, row: RoomTaskRow, *, status: str | None = None, note: str | None = None,
                      extend_seconds: int | None = None, next_action: str | None = None,
                      priority: int | None = None, refs: list[dict[str, Any]] | None = None,
                      project: str | None = None, depends_on: list[str] | None = None,
                      auto_pickup: bool | None = None, responsible: str | None = None) -> dict[str, Any]:
    """Строку заблокировал и сверил `held_row`. При переносе в проект барьер файлов взят до неё."""
    room, task_id, agent, fencing_token = row.room, row.task_id, row.lease_holder, row.fencing_token
    clean = check_changes(task_id, status=status, priority=priority, refs=refs, project=project,
                          depends_on=depends_on, responsible=responsible)
    clean_refs, clean_deps, clean_project, clean_resp = (
        clean["refs"], clean["depends_on"], clean["project"], clean["responsible"])
    if (await attestation_for(s, room, task_id)
            and (agent != "dot" or status is not None or note is not None
                 or next_action is not None or priority is not None or refs is not None
                 or project is not None or depends_on is not None
                 or auto_pickup is not None or responsible is not None)):
        raise TaskBusy("attested task permits only dot lease renewal")
    if (_unconfirmed_voice(row.refs)
            and (auto_pickup is True or (clean_refs is not None
                                         and not _unconfirmed_voice(clean_refs)))):
        raise TaskBusy("unconfirmed voice source cannot remove hold")
    if status == "in_progress" and (await owner_block(s, row)).active:
        raise OwnerBlock(f"update: task {task_id!r} awaits the owner; "
                         "status in_progress needs the owner's resolution first")
    if (clean_project is not None and is_jira_only(project=clean_project)
            and not is_jira_only(project=row.project)):
        raise JiraOnly()  # перенос в IT STEP; старая карточка IT STEP живёт как раньше
    key = project_key_or_none(clean_project) if batch_mode() != "off" else None
    if key is not None and key != project_key_or_none(row.project):
        # files collide inside one project, so a card that moves with its holder is checked again
        taker = file_barrier.Taker(agent, row.holder_instance, row.holder_session)
        if reason := await file_barrier.refusal(s, row, taker, via="move",
                                                card=replace(Card.of(row), project=key)):
            raise TaskBusy(reason)
    now = utc_naive_now()
    if (note is not None or status is not None) and status != "blocked" and (
            reason := await not_its_turn(s, row, now)):
        raise TaskBusy(reason)
    prev_status = row.status
    renewal = renewal_note(row, now)
    # The first request must stay known: the choice of a device does not follow notes of the holder.
    replaced = ({"before": {"next_action": row.next_action or ""}}
                if next_action is not None and next_action != row.next_action else {})
    metadata_changed = any(value is not None and value != getattr(row, key)
                           for key, value in (
                               ("next_action", next_action), ("responsible", clean_resp),
                               ("priority", priority), ("project", clean_project),
                               ("refs", clean_refs), ("depends_on", clean_deps),
                               ("auto_pickup", auto_pickup)))
    if status is not None:
        move(row, status, by=By.HOLDER)
    if note is not None:
        row.note = note
    if extend_seconds is not None:
        from vera_shared.room.qa_release import preserve_review_lease
        previous_until = row.lease_until
        row.lease_until = now + timedelta(seconds=extend_seconds)
        await preserve_review_lease(s, row, previous_until)
    if next_action is not None:
        row.next_action = next_action
    if priority is not None:
        row.priority = priority
    if clean_refs is not None:
        row.refs = clean_refs
    if clean_project is not None and clean_project != row.project:
        # A move never opens a card. The mark is cleared on its own, see privacy.mark_card.
        row.personal = is_personal(row)
        row.project = clean_project
    if clean_deps is not None:
        row.depends_on = clean_deps
    if auto_pickup is not None:
        row.auto_pickup = auto_pickup
    if clean_resp is not None:
        row.responsible = clean_resp
    row.updated_at = row.holder_seen_at = now
    ended: dict[str, str] = {}
    if status is not None or note is not None:
        # Only substantive progress can clear a wait or advance last_progress_at.
        row.last_progress_at = now
        row.last_progress_text = note if note is not None else f"status: {status}"
        ended = ended_wait(clear_holder_wait(row), now)
        kind = "progress"
        # переход блокировки пишется раньше progress: Гантт не рисует вспышку работы
        flip = ("blocked" if status == "blocked" and prev_status != "blocked" else
                "unblocked" if prev_status == "blocked" and status == "in_progress"
                else None)
        if flip:
            await record_event(s, room=room, task_id=task_id, kind=flip, agent=agent, at=now,
                               session=row.holder_session, account=row.holder_account,
                               fencing_token=fencing_token, text=note if flip == "blocked" else None,
                               data={"status": status})
    else:
        kind = "metadata_updated"
    data: dict[str, Any] | None = {"status": status} if status is not None else None
    if kind == "metadata_updated":
        data = {"metadata_changed": True}
    if auto_pickup is not None:
        data = {**(data or {}), "auto_pickup": auto_pickup}
    if replaced:
        data = {**(data or {}), **replaced}
    if kind == "progress" or metadata_changed:
        await record_event(s, room=room, task_id=task_id, kind=kind, agent=agent, at=now,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=fencing_token, text=note,
                           data=data)
    if kind != "progress" and renewal:
        await record_event(s, room=room, task_id=task_id, kind="heartbeat", agent=agent, at=now,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=fencing_token, data=renewal)
    await keep_waiting(s, row, now)
    await s.flush()
    await s.refresh(row)
    return {**task_dict(row), **ended}


async def release(*, room: str, task_id: str, agent: str, fencing_token: int,
                  status: str, note: str | None = None, owner_result: str | None = None,
                  instance: str | None = None, keep_wait: bool = True,
                  executor_quota_seconds: int | None = None, pause_self: bool = False,
                  review: str | None = None,
                  ci: tuple[CiCheck, HandIn] | None = None) -> dict[str, Any]:
    """keep_wait=False: ожидание было частью работы самого отпускающего и кончилось вместе с ней.
    review: что сдано на проверку. Карточка ждёт проверяющего, а не помощи.
    ci: полный CI сданного, его ожидание начинается вместе с освобождением."""
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance, files=False,
                             text="\n".join(filter(None, (note, owner_result))))
        return await release_held(s, row, status=status, note=note, owner_result=owner_result, keep_wait=keep_wait,
                                  executor_quota_seconds=executor_quota_seconds, pause_self=pause_self,
                                  review=review, ci=ci)


async def release_held(s: AsyncSession, row: RoomTaskRow, *, status: str, note: str | None = None,
                       owner_result: str | None = None, keep_wait: bool = True,
                       executor_quota_seconds: int | None = None, pause_self: bool = False,
                       review: str | None = None,
                       ci: tuple[CiCheck, HandIn] | None = None) -> dict[str, Any]:
    """Строку заблокировал и сверил `held_row` в этой же транзакции."""
    room, task_id, agent, fencing_token = row.room, row.task_id, row.lease_holder, row.fencing_token
    delivery: dict[str, Any] = {"status": status}
    if executor_quota_seconds is not None:
        if status != "open" or not 60 <= executor_quota_seconds <= 7 * 86400:
            raise ValueError("executor quota return requires open and a bounded reset")
        delivery["executor_quota"] = True
    if owner_result is not None:
        if status != "done":
            raise ValueError("owner_result requires done")
        delivery["owner_result"] = owner_result_text(owner_result)
    if status not in RELEASE_STATUSES:
        raise ValueError(f"release status must be one of {', '.join(RELEASE_STATUSES)}")
    if await attestation_for(s, room, task_id) and (status != "open" or executor_quota_seconds is not None):
        raise TaskBusy("attested task needs receipt completion or open release")
    state = await owner_block(s, row)
    if state.active and status != "blocked":
        raise OwnerBlock(f"release({status}): task {task_id!r} awaits the owner "
                         f"({', '.join(state.reasons())}); release only to blocked")
    if status == "done":
        from vera_shared.room.qa_release import require_review
        await require_review(s, row)
        if reason := await not_its_turn(s, row, utc_naive_now()):
            raise TaskBusy(reason)
    now = utc_naive_now()
    capacity_wait = (row.auto_pickup and quota_only(row.waiting_reason) and not row.waiting_decision_owner
                     and not await awaited_ci(s, row) and not await unresolved(s, room, task_id))
    if executor_quota_seconds is not None:
        if not row.auto_pickup:
            raise TaskBusy("manual-pickup card retains its holder wait")
        if row.pending_handoff_to or await unresolved(s, room, task_id):
            raise TaskBusy("confirm the previous run or handoff before returning the card for quota")
        from vera_shared.office.dispatch.waits_repo import record_quota_pause
        from vera_shared.office.registry.registry_repo import executor_for_update

        # A caller may pause only its own witnessed instance and epoch.
        if pause_self and row.holder_instance:
            registered = await executor_for_update(s, row.holder_instance)
            if (registered and registered.principal == agent
                    and registered.epoch == row.holder_epoch):
                until = now + timedelta(seconds=executor_quota_seconds)
                registered.paused_until = max(registered.paused_until or now, until)
                record_quota_pause(s, registered.executor_id, now, until)
    drop_lease(row, (*LEASE, *HANDOFF))
    if status != OPEN:
        move(row, status, by=By.RELEASE)
    if (status != "open" or not keep_wait or not row.waiting_until or row.waiting_until <= now
            or capacity_wait):
        clear_holder_wait(row)
        if capacity_wait:
            await record_event(s, room=room, task_id=task_id, kind="wait_resolved", agent=agent, at=now,
                               session=row.holder_session, account=row.holder_account,
                               fencing_token=fencing_token, data={"executor_quota": True})
    if note is not None:
        row.note = note
    row.updated_at = now
    await record_event(
        s, room=room, task_id=task_id, kind="done" if status == "done" else "released",
        agent=agent, at=now, session=row.holder_session, account=row.holder_account,
        fencing_token=fencing_token, text=note, data=delivery,
    )
    if review is not None:
        await record_event(s, room=room, task_id=task_id, kind="review", agent=agent, at=now,
                           fencing_token=fencing_token, text=f"Сдано на проверку: {review}")
        if ci is not None:
            await ci_hand_in.start(s, row, agent, *ci)
    await keep_waiting(s, row, row.updated_at)
    if status == OPEN:  # last: the journal and the rest of the batch still need the holder
        return_to_queue(row, by=By.RELEASE, now=now)
        await s.flush()
    await s.refresh(row)
    return task_dict(row)
