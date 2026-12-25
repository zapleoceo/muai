"""Внимание для набора задач: подтягивает вопросы, паузы и время захвата одним заходом."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine
from vera_shared.office.question_route import jira_only
from vera_shared.room.attention import Attention, attention, attention_dict
from vera_shared.room.owner_block import BY_OWNER, fold_pauses, parse_snooze, snooze_event
from vera_shared.room.review_guard import handed_in
from vera_shared.room.task_view import task_dict
from vera_shared.room.work_start import BATCH
from vera_shared.timeutil import parse_iso_naive


async def _question_helpers(s: AsyncSession, cards: dict[tuple[str, str], RoomTaskRow],
                            ) -> dict[tuple[str, str], tuple[str, datetime | None]]:
    """Карточки, где ни один открытый вопрос не у владельца: у кого они и с какого времени Duet и Dot их не закрыли.

    Повтор уже был, а вопрос открыт. Сообщение «разбираюсь» его не закрывает."""
    q, mark, delivery = RoomTaskQuestionRow, aliased(ConsoleStudioItemRow), aliased(ConsoleStudioItemRow)
    found: dict[tuple[str, str], set[str]] = {}
    silent: dict[tuple[str, str], datetime] = {}
    for room, tid, asked_by, body, told in (await s.execute(
            select(q.room, q.task_id, q.asked_by, mark.body,
                   or_(pm_engine.confirmation().is_not(None), delivery.id.is_not(None)))
            .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
            .where(q.room.in_({room for room, _ in cards}), q.task_id.in_([tid for _, tid in cards]), q.status == "open"))).all():
        body = body or {}
        if (card := cards.get((room, tid))) and jira_only(card):
            found.setdefault((room, tid), set()).add(pm_engine.WITH_JIRA)
            continue
        found.setdefault((room, tid), set()).add(pm_engine.holder(body.get("state"), asked_by, told))
        if body.get(pm_engine.REPEATED):
            since = parse_iso_naive(body["at"])
            silent[room, tid] = min(silent.get((room, tid), since), since)
    return {key: (" и ".join(pm_engine.HELPERS[name] for name in sorted(names)), silent.get(key))
            for key, names in found.items() if pm_engine.WITH_OWNER not in names}


async def attention_map(s: AsyncSession, rows: list[RoomTaskRow],
                        now: datetime) -> dict[tuple[str, str], Attention]:
    if not rows:
        return {}
    ids = [r.task_id for r in rows]
    rooms = {r.room for r in rows}
    asked_rows = (await s.execute(
        select(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id,
               func.min(RoomTaskQuestionRow.asked_at))
        .where(RoomTaskQuestionRow.room.in_(rooms), RoomTaskQuestionRow.task_id.in_(ids),
               RoomTaskQuestionRow.status == "open")
        .group_by(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id))).all()
    asked = {(room, tid): at for room, tid, at in asked_rows}
    helpers = await _question_helpers(s, {(r.room, r.task_id): r for r in rows})
    answered_rows = (await s.execute(
        select(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id,
               func.min(RoomTaskAnswerRow.answered_at))
        .join(RoomTaskAnswerRow, RoomTaskAnswerRow.qid == RoomTaskQuestionRow.qid)
        .where(RoomTaskQuestionRow.room.in_(rooms), RoomTaskQuestionRow.task_id.in_(ids),
               RoomTaskQuestionRow.status == "answered")
        .group_by(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id))).all()
    answered = {(room, tid): at for room, tid, at in answered_rows}
    events = (await s.execute(
        select(RoomTaskEventRow.room, RoomTaskEventRow.task_id, RoomTaskEventRow.kind,
               RoomTaskEventRow.at, RoomTaskEventRow.data)
        .where(RoomTaskEventRow.room.in_(rooms), RoomTaskEventRow.task_id.in_(ids),
               RoomTaskEventRow.kind.in_(("paused", "resumed", "claimed")) | snooze_event())
        .order_by(RoomTaskEventRow.id))).all()
    pauses: dict[tuple[str, str], list[tuple[str, dict[str, Any] | None]]] = {}
    claimed: dict[tuple[str, str], datetime] = {}
    batched: set[tuple[str, str]] = set()
    snoozed: dict[tuple[str, str], datetime | None] = {}
    for room, tid, kind, at, data in events:
        if kind == "claimed":
            claimed[(room, tid)] = at
            (batched.add if (data or {}).get(BATCH) else batched.discard)((room, tid))
        elif kind == "unblocked":
            snoozed.pop((room, tid), None)
        elif kind == "watchdog_action":
            # Только последняя явная отсрочка. Отчёты сторожа её не отменяют.
            snoozed[(room, tid)] = parse_snooze(data)
        else:
            pauses.setdefault((room, tid), []).append((kind, data))
    held = [r.task_id for r in rows if r.status == "blocked"]
    review = {tuple(key) for key in await s.execute(select(RoomTaskRow.room, RoomTaskRow.task_id).where(
        RoomTaskRow.room.in_(rooms), RoomTaskRow.task_id.in_(held), handed_in()))} if held else set()
    folded = {key: fold_pauses(evs) for key, evs in pauses.items()}
    paused = {key: any(st.values()) for key, st in folded.items()}
    found = {(r.room, r.task_id): attention(
        r, now, open_question_at=asked.get((r.room, r.task_id)),
        question_with=helpers.get((r.room, r.task_id), (None, None))[0],
        question_silent_since=helpers.get((r.room, r.task_id), (None, None))[1],
        paused=paused.get((r.room, r.task_id), False),
        owner_paused=folded.get((r.room, r.task_id), {}).get(BY_OWNER, False),
        snoozed_until=snoozed.get((r.room, r.task_id)),
        claimed_at=claimed.get((r.room, r.task_id)),
        answered_at=answered.get((r.room, r.task_id)),
        in_review=(r.room, r.task_id) in review) for r in rows}
    return found | {key: replace(found[key], batched=True) for key in batched & found.keys()}


async def tasks_with_attention(s: AsyncSession, rows: list[RoomTaskRow],
                               now: datetime) -> list[dict[str, Any]]:
    amap = await attention_map(s, rows, now)
    return [{**task_dict(r), "attention": attention_dict(amap[(r.room, r.task_id)])}
            for r in rows]
