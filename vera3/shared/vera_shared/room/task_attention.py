"""Внимание для набора задач: подтягивает вопросы, паузы и время захвата одним заходом.

Число запросов зависит только от числа частей `owner_block.key_parts`, не от карточек: из
событий база отдаёт по карточке последнюю паузу владельца и держателя, последний захват,
последнюю отсрочку и последнее слово о сдаче на проверку (`owner_block.last_events`), а не всю историю."""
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
from vera_shared.room.owner_block import (
    BY_OWNER,
    Key,
    folded_pauses,
    key_parts,
    last_events,
    of_keys,
    pause_slots,
    snooze_event,
    snooze_of,
)
from vera_shared.room.review_guard import hand_in_news, handed_in
from vera_shared.room.task_view import task_dict
from vera_shared.room.work_start import BATCH
from vera_shared.timeutil import parse_iso_naive

CLAIMED, SNOOZE, HAND_IN = "claimed", "snooze", "hand_in"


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
        if (room, tid) not in cards:  # чужая пара из IN по комнатам и номерам
            continue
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


def attention_slots() -> dict[str, Any]:
    """Условия `last_events` для внимания: паузы, последний захват, последняя отсрочка и сдача на проверку.

    Для отсрочки берётся последнее из явной отсрочки владельца и его «Продолжить»: отчёты
    сторожа под условие не попадают и её не отменяют."""
    return {**pause_slots(), CLAIMED: RoomTaskEventRow.kind == "claimed", SNOOZE: snooze_event(),
            HAND_IN: hand_in_news()}


async def _first_question_marks(s: AsyncSession, part: list[Key],
                                ) -> tuple[dict[Key, datetime], dict[Key, datetime]]:
    """Самый ранний открытый вопрос и самый ранний ответ на ещё не подтверждённый вопрос."""
    q, mine = RoomTaskQuestionRow, set(part)
    asked_rows = (await s.execute(
        select(q.room, q.task_id, func.min(q.asked_at))
        .where(of_keys(q.room, q.task_id, part), q.status == "open")
        .group_by(q.room, q.task_id))).all()
    answered_rows = (await s.execute(
        select(q.room, q.task_id, func.min(RoomTaskAnswerRow.answered_at))
        .join(RoomTaskAnswerRow, RoomTaskAnswerRow.qid == q.qid)
        .where(of_keys(q.room, q.task_id, part), q.status == "answered")
        .group_by(q.room, q.task_id))).all()
    return ({(room, tid): at for room, tid, at in asked_rows if (room, tid) in mine},
            {(room, tid): at for room, tid, at in answered_rows if (room, tid) in mine})


async def attention_map(s: AsyncSession, rows: list[RoomTaskRow],
                        now: datetime) -> dict[tuple[str, str], Attention]:
    """Внимание для набора карточек: по четыре запроса на часть `key_parts`, а не на карточку."""
    if not rows:
        return {}
    cards = {(r.room, r.task_id): r for r in rows}
    asked: dict[Key, datetime] = {}
    answered: dict[Key, datetime] = {}
    helpers: dict[Key, tuple[str, datetime | None]] = {}
    for part in key_parts(cards):
        first_asked, first_answered = await _first_question_marks(s, part)
        asked |= first_asked
        answered |= first_answered
        helpers |= await _question_helpers(s, {key: cards[key] for key in part})
    last = await last_events(s, cards, attention_slots())
    found: dict[Key, Attention] = {}
    for r in rows:
        key = (r.room, r.task_id)
        marks = last.get(key, {})
        folded = folded_pauses(marks)
        claim = marks.get(CLAIMED)
        found[key] = attention(
            r, now, open_question_at=asked.get(key),
            question_with=helpers.get(key, (None, None))[0],
            question_silent_since=helpers.get(key, (None, None))[1],
            paused=any(folded.values()), owner_paused=folded[BY_OWNER],
            snoozed_until=snooze_of(marks.get(SNOOZE)),
            claimed_at=claim[2] if claim else None,
            answered_at=answered.get(key),
            in_review=r.status == "blocked" and handed_in(marks.get(HAND_IN)))
        if claim and (claim[3] or {}).get(BATCH):
            found[key] = replace(found[key], batched=True)
    return found


async def tasks_with_attention(s: AsyncSession, rows: list[RoomTaskRow],
                               now: datetime) -> list[dict[str, Any]]:
    amap = await attention_map(s, rows, now)
    return [{**task_dict(r), "attention": attention_dict(amap[(r.room, r.task_id)])}
            for r in rows]
