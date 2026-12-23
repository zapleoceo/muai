"""Проход дисциплины O1: раз в проход сторожа, каждая карточка в своей транзакции.

Шаг пишется в office_discipline_log всегда (уникален на якорь, поэтому два прохода не
дублируют). В режиме on шаг ещё и выполняется: напоминание держателю, эскалация всем,
снятие аренды (fencing прежний — старый держатель писать не сможет) и предложение
следующему исполнителю из agents.pick. Ничьего подтверждения не ждём (T1 §0 п. 2)."""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.pick.router import PickRouter, pick_executor
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room import discipline_repo as repo
from vera_shared.room.attention import UNASSIGNED
from vera_shared.room.discipline_mode import discipline_mode
from vera_shared.room.discipline_rules import HANDOVER_STEPS, Step, due_steps, rule_for
from vera_shared.room.messages import add_message
from vera_shared.room.review_guard import under_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
AGENT = "watchdog"

_TEXTS = {
    "remind": "{who}, отметки нет больше 30 минут. Запишите результат; через 15 минут "
              "без прогресса карточка перейдёт следующему исполнителю.",
    "nudge": "{who}, 15 минут без попытки. Сделайте шаг или напишите, что мешает.",
    "escalate": "30 минут без попытки. Кто может помочь или взять — берите.",
    "release": "Отметки нет 45 минут: аренда {who} снята, карточка открыта.",
    "handoff": "45 минут без попытки: карточка передаётся.",
}


async def discipline_pass(router: PickRouter, now: datetime | None = None
                          ) -> list[tuple[str, str, str]]:
    mode = discipline_mode()
    if mode == "off":
        return []
    now = now or utc_naive_now()
    async with get_session() as s:
        ids = await repo.candidate_ids(s)
    done: list[tuple[str, str, str]] = []
    for room, task_id in ids:
        try:
            done += [(room, task_id, st) for st in await _check(router, room, task_id, now, mode)]
        except Exception:
            log.exception("discipline: task %s/%s failed", room, task_id)
    return done


async def _check(router: PickRouter, room: str, task_id: str, now: datetime,
                 mode: str) -> list[str]:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (room, task_id), with_for_update=True)
        if (row is None or is_self_pickup(row.project)
                or await attestation_for(s, room, task_id)):
            return []
        label = (await attention_map(s, [row], now))[(room, task_id)]
        if (label.owner_paused or row.waiting_decision_owner or row.pending_handoff_to
                or (row.waiting_until and row.waiting_until > now)):
            return []
        state = label.state
        rule = rule_for(state)
        anchor = await repo.last_attempt_at(s, room, task_id)
        if state == UNASSIGNED:  # открыта заново — отсчёт с момента, когда её отпустили
            anchor = max(filter(None, (anchor, row.updated_at)))
        if rule is None or anchor is None:
            return []
        steps = due_steps(rule, anchor=anchor, next_checkpoint_at=row.next_checkpoint_at,
                          done=await repo.done_steps(s, room, task_id, rule, anchor, mode),
                          now=now)
        if steps and await under_review(s, row):
            return []
        written: list[str] = []
        for step in steps:
            target = (await pick_executor(router, row.project, now.replace(tzinfo=UTC),
                                          exclude=frozenset(filter(None, [row.holder_instance])))
                      if step.step in HANDOVER_STEPS else None)
            if not await repo.record_step(
                    s, room=room, task_id=task_id, rule=step.rule, step=step.step,
                    anchor=step.anchor, mode=mode, decided_at=now, holder=row.lease_holder,
                    target=target, data={"state": state, "due_at": step.due_at.isoformat()}):
                continue
            if mode == "on":
                await _act(s, row, step, target, now)
            written.append(step.step)
        return written


async def _act(s: AsyncSession, row: RoomTaskRow, step: Step, target: str | None,
               now: datetime) -> None:
    who = row.holder_session or row.lease_holder or "исполнитель"
    text = _TEXTS[step.step].format(who=who)
    if step.step in HANDOVER_STEPS:
        if row.lease_holder:
            row.status, row.lease_holder, row.lease_until = "open", None, None
            row.pending_handoff_to, row.updated_at = None, now
        text += f" Предлагается {target}." if target else " Исполнителя с доступом сейчас нет."
    await record_event(s, room=row.room, task_id=row.task_id, kind="watchdog_action",
                       fencing_token=row.fencing_token, text=text, source_kind=SERVICE,
                       data={"action": "discipline", "rule": step.rule, "step": step.step,
                             "target": target})
    to = row.lease_holder if step.step in ("remind", "nudge") else None
    await add_message(s, room=row.room, message_id=f"discipline-{uuid.uuid4().hex[:16]}",
                      from_agent=AGENT, to_agent=to, task_id=row.task_id,
                      body=f"Сторож: {text} ({row.task_id})", status="request")
