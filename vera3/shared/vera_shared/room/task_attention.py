"""Внимание для набора задач: подтягивает вопросы, паузы и время захвата одним заходом."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, literal_column, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.room.attention import CANCELLED, DONE, Attention, attention, attention_dict
from vera_shared.room.owner_block import BY_OWNER, fold_pauses
from vera_shared.room.task_view import task_dict


async def attention_map(s: AsyncSession, rows: list[RoomTaskRow],
                        now: datetime) -> dict[tuple[str, str], Attention]:
    """Один запрос на набор: вопросы, ответы, паузы и захваты только незакрытых задач —
    у done/cancelled состояние от них не зависит."""
    if not rows:
        return {}
    live = [r for r in rows if r.status not in (DONE, CANCELLED)]
    asked: dict[tuple[str, str], datetime] = {}
    answered: dict[tuple[str, str], datetime] = {}
    pauses: dict[tuple[str, str], list[tuple[str, dict[str, Any] | None]]] = {}
    claimed: dict[tuple[str, str], datetime] = {}
    if live:
        for room, tid, kind, at, data in (await s.execute(_inputs(live))).all():
            key = (room, tid)
            if kind == _ASKED:
                asked[key] = at
            elif kind == _ANSWERED:
                answered[key] = at
            elif kind == "claimed":
                claimed[key] = at
            else:
                pauses.setdefault(key, []).append((kind, data))
    folded = {key: fold_pauses(evs) for key, evs in pauses.items()}
    paused = {key: any(st.values()) for key, st in folded.items()}
    return {(r.room, r.task_id): attention(
        r, now, open_question_at=asked.get((r.room, r.task_id)),
        paused=paused.get((r.room, r.task_id), False),
        owner_paused=folded.get((r.room, r.task_id), {}).get(BY_OWNER, False),
        claimed_at=claimed.get((r.room, r.task_id)),
        answered_at=answered.get((r.room, r.task_id))) for r in rows}


# метки строк вопросов в общем UNION; в журнале таких видов нет
_ASKED, _ANSWERED = "~asked", "~answered"


def _inputs(rows: list[RoomTaskRow]) -> Select[Any]:
    q, a, e = RoomTaskQuestionRow, RoomTaskAnswerRow, RoomTaskEventRow
    ids, rooms = [r.task_id for r in rows], {r.room for r in rows}
    # литералы и NULL без параметров: asyncpg не выводит тип параметра внутри UNION
    asked = (select(q.room, q.task_id, literal_column(f"'{_ASKED}'").label("kind"),
                    func.min(q.asked_at).label("at"), literal_column("NULL").label("data"),
                    literal_column("NULL").label("id"))
             .where(q.room.in_(rooms), q.task_id.in_(ids), q.status == "open")
             .group_by(q.room, q.task_id))
    answered = (select(q.room, q.task_id, literal_column(f"'{_ANSWERED}'"),
                       func.min(a.answered_at), literal_column("NULL"), literal_column("NULL"))
                .join(a, a.qid == q.qid)
                .where(q.room.in_(rooms), q.task_id.in_(ids), q.status == "answered")
                .group_by(q.room, q.task_id))
    events = (select(e.room, e.task_id, e.kind, e.at, e.data, e.id)
              .where(e.room.in_(rooms), e.task_id.in_(ids),
                     e.kind.in_(("paused", "resumed", "claimed"))))
    union = union_all(events, asked, answered).subquery()
    c = union.c
    return select(c.room, c.task_id, c.kind, c.at, c.data).order_by(c.id)


async def tasks_with_attention(s: AsyncSession, rows: list[RoomTaskRow],
                               now: datetime) -> list[dict[str, Any]]:
    amap = await attention_map(s, rows, now)
    return [{**task_dict(r), "attention": attention_dict(amap[(r.room, r.task_id)])}
            for r in rows]
