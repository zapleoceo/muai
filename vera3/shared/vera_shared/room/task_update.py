"""Правка карточки под арендой: `update` берёт и сверяет строку, `update_held` пишет поля,
статус, заметку, продление и события журнала. Захват — `task_take`, освобождение — `task_lifecycle`."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import file_barrier
from vera_shared.office.batch_claims import keep_waiting, not_its_turn
from vera_shared.office.batches import Card, batch_mode
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.jira_only import JiraOnly, is_jira_only
from vera_shared.room.owner_block import OwnerBlock, owner_block
from vera_shared.room.personal import is_personal
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import check_changes
from vera_shared.room.task_lease import (
    _unconfirmed_voice,
    clear_holder_wait,
    ended_wait,
    held_row,
    renewal_note,
)
from vera_shared.room.task_steps import steps_count, tick_step
from vera_shared.room.task_view import task_dict
from vera_shared.room.transitions import By, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for


async def update(*, room: str, task_id: str, agent: str, fencing_token: int,
                 status: str | None = None, note: str | None = None,
                 extend_seconds: int | None = None, next_action: str | None = None,
                 priority: int | None = None, refs: list[dict[str, Any]] | None = None,
                 project: str | None = None, depends_on: list[str] | None = None,
                 auto_pickup: bool | None = None,
                 responsible: str | None = None, instance: str | None = None,
                 steps: list[Any] | None = None, step_done: int | None = None,
                 links: list[Any] | None = None) -> dict[str, Any]:
    check_changes(task_id, status=status, priority=priority, refs=refs, project=project, depends_on=depends_on,
                  responsible=responsible, steps=steps, links=links)
    async with get_session() as s:
        if project is not None:
            await file_barrier.enter(s)
        row = await held_row(s, room, task_id, agent, fencing_token, instance, text=note)
        return await update_held(
            s, row, status=status, note=note, extend_seconds=extend_seconds, next_action=next_action,
            priority=priority, refs=refs, project=project, depends_on=depends_on,
            auto_pickup=auto_pickup, responsible=responsible, steps=steps, step_done=step_done,
            links=links)


async def update_held(s: AsyncSession, row: RoomTaskRow, *, status: str | None = None, note: str | None = None,
                      extend_seconds: int | None = None, next_action: str | None = None,
                      priority: int | None = None, refs: list[dict[str, Any]] | None = None,
                      project: str | None = None, depends_on: list[str] | None = None,
                      auto_pickup: bool | None = None, responsible: str | None = None,
                      steps: list[Any] | None = None, step_done: int | None = None,
                      links: list[Any] | None = None) -> dict[str, Any]:
    """Строку заблокировал и сверил `held_row`. При переносе в проект барьер файлов взят до неё."""
    room, task_id, agent, fencing_token = row.room, row.task_id, row.lease_holder, row.fencing_token
    clean = check_changes(task_id, status=status, priority=priority, refs=refs, project=project,
                          depends_on=depends_on, responsible=responsible, steps=steps, links=links)
    clean_refs, clean_deps, clean_project, clean_resp = (
        clean["refs"], clean["depends_on"], clean["project"], clean["responsible"])
    clean_steps, clean_links = clean["steps"], clean["links"]
    if step_done is not None:  # отметка ставится в только что присланный список, если он есть
        clean_steps = tick_step(clean_steps if clean_steps is not None else list(row.steps or []), step_done)
    if (await attestation_for(s, room, task_id)
            and (agent != "dot" or status is not None or note is not None
                 or next_action is not None or priority is not None or refs is not None
                 or project is not None or depends_on is not None
                 or auto_pickup is not None or responsible is not None or clean_steps is not None or clean_links is not None)):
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
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    if next_action is not None and next_action != row.next_action:
        before["next_action"] = row.next_action or ""
    if clean_resp is not None and clean_resp != row.responsible:
        before["responsible"] = row.responsible
        after["responsible"] = clean_resp
    metadata_changed = any(value is not None and value != getattr(row, key)
                           for key, value in (
                               ("next_action", next_action), ("responsible", clean_resp),
                               ("priority", priority), ("project", clean_project),
                               ("refs", clean_refs), ("depends_on", clean_deps),
                               ("auto_pickup", auto_pickup), ("steps", clean_steps), ("links", clean_links)))
    if status is not None:
        move(row, status, by=By.HOLDER)
    if note is not None:
        row.note = note
    if extend_seconds is not None:
        row.lease_until = now + timedelta(seconds=extend_seconds)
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
    if clean_links is not None:
        row.links = clean_links
    steps_changed = clean_steps is not None and clean_steps != list(row.steps or [])
    if steps_changed:
        row.steps = clean_steps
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
    if steps_changed:
        data = {**(data or {}), "steps": steps_count(clean_steps) or "0/0"}
    if before:
        data = {**(data or {}), "before": before}
    if after:
        data = {**(data or {}), "after": after}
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
