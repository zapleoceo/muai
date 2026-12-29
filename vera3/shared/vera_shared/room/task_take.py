"""Взятие и продление аренды задачи: захват (`claim`), в том числе возврат владельца
и перехват. Правка под арендой — `task_update`, освобождение — `task_lifecycle`."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import file_barrier, fitness, pm_lease_refusal, quota_order
from vera_shared.office.batch_claims import BATCH, batch_id, keep_waiting
from vera_shared.office.batches import Card, batch_mode, clean_files, new_files
from vera_shared.office.executors.broker_reservations import take_turn
from vera_shared.office.pm_estimates import pm_rows, shown_estimate
from vera_shared.room import estimate
from vera_shared.room.claim_gate import answered_questions, check_new_lease
from vera_shared.room.claim_refusals import note_refusal
from vera_shared.room.jira_only import require_not_jira_only
from vera_shared.room.late_renewal import regain
from vera_shared.room.lease_check import resolve_instance
from vera_shared.room.privacy import initial_mark
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import (
    _unconfirmed_voice,
    apply_claim,
    claim_event,
    renewal_note,
    require_instance_if_canary,
)
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.room.task_view import task_dict
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


async def claim(*, room: str, task_id: str, agent: str, lease_seconds: int,
                title: str | None = None, paths: list[str] | None = None,
                session: str | None = None, account: str | None = None,
                instance: str | None = None, takeover: bool = False,
                estimate_hours: float | str | None = None,
                estimate_reason: str | None = None,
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
            await regain(s, row, agent, identity, files=False)  # they are checked below, once
            own_live = bool(row.lease_holder == agent and row.lease_until
                            and row.lease_until > now)
            if not own_live and (refusal := await check_new_lease(
                    s, row, now, agent=agent, via="claim")) is not None:
                raise TaskBusy(refusal.message)
            new_binding = (not own_live or row.holder_instance != (identity.instance_id if identity else None)
                           or session and session != row.holder_session)
            if new_binding and (reason := await pm_lease_refusal.refusal(
                    s, row, now, agent, session, identity, explicit=True)):
                raise TaskBusy(reason)
            taker = file_barrier.Taker(agent, identity.instance_id if identity else None, session)
            files = file_barrier.Verdict()
            if batch_mode() != "off" and (card := _new_work(row, paths, own_live=own_live)):
                files = await file_barrier.verdict(s, row, taker, via="claim", card=card)
            if files.refusal:
                raise TaskBusy(files.refusal)
            quota = quota_order.Verdict()
            renews = own_live and (not takeover or row.holder_instance == taker.instance_id)
            # a holder that comes back after its term goes on, a takeover from another instance is a new holder
            if not renews and not taker.holds(row):
                quota = await quota_order.named_card(s, row, agent, identity)
            if quota.refusal:
                raise TaskBusy(quota.refusal)
            warning = (await fitness.claim_warning(s, row, identity.instance_id if identity else None)
                       if new_binding else None)
            # the note may name a personal card, so only the holder reads it: the journal has its own text of it
            told = " ".join(filter(None, (files.note, warning)))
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
            if not attested and estimate_hours is not None and not (estimate_reason or "").strip():
                pm = (await pm_rows(s, [row])).get((room, task_id), {})
                if initial := shown_estimate(pm):
                    before = row.estimate_hours if row.estimate_hours is not None else initial["hours"]
                    if estimate.hours(estimate_hours) != before:
                        raise ValueError("Укажите причину новой оценки в estimate_reason.")
            estimated = {} if attested else estimate.record(row, estimate_hours, estimate_reason)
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
                    **({"warning": told} if told else {}),
                    **estimate.hint_field(estimate.claim_hint(row, estimate_hours, estimated))}
    except TaskBusy as exc:
        await note_refusal(room=room, task_id=task_id, agent=agent, session=session, instance=instance,
                           reason=str(exc))
        raise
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
