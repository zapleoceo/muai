"""The event a wait is tied to: a finished card, an answered question or a finished CI check.

Only an exact mark at the start of the reason proves the link: `depends_on=<id>` (one or several) or
`question=<qid>`. A number inside the free text may be context or a negation, so it proves nothing.
The check has no mark: the server stores it in the data of the `waiting` event."""
from __future__ import annotations

import re

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.privacy import visible
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_status import FINAL_STATUSES

DEPENDS, QUESTION = "depends_on", "question"
WAIT_PIN_CLEARED = "wait_pin_cleared"
_MARK = re.compile(rf"({DEPENDS}|{QUESTION})=([^\s,;]+)(?:[\s,;]+|$)")
_LATE = re.compile(rf"(?:{DEPENDS}|{QUESTION})\s*=")
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _marked(reason: str | None, kind: str) -> list[str]:
    """Values of the marks that open the reason. Marks of two kinds or a mark further on prove nothing."""
    text, at, found = (reason or "").strip(), 0, []
    while mark := _MARK.match(text, at):
        found.append(mark.groups())
        at = mark.end()
    if _LATE.search(text, at) or any(name != kind for name, _ in found):
        return []
    return [value for _, value in found]


def claim_target(reason: str | None) -> str | None:
    """A single explicit milestone. No inference from prose or mixed conditions."""
    match = re.fullmatch(r"claimed=([A-Za-z0-9_.-]{1,128})", (reason or "").strip())
    return match[1] if match else None


def has_mark(reason: str) -> bool:
    return bool(_LATE.search(reason) or claim_target(reason))


def awaited_cards(row: RoomTaskRow) -> set[str]:
    """Marked cards, if every one of them is a dependency. One unknown card leaves the wait to its timer."""
    marked = set(_marked(row.waiting_reason, DEPENDS))
    return marked if marked <= set(row.depends_on or []) - {row.task_id} else set()


async def wait_events(s: AsyncSession, rows: list[RoomTaskRow]) -> dict[str, RoomTaskEventRow]:
    """The latest events for the current reasons, including waits carried across an explicit pin cleanup."""
    if not rows:
        return {}
    event, cards = RoomTaskEventRow, {row.task_id: row for row in rows}
    last = select(func.max(event.id)).where(
        event.room == rows[0].room, event.task_id.in_(cards), event.kind == "waiting").group_by(event.task_id)
    waits = {wait.task_id: wait for wait in await s.scalars(select(event).where(event.id.in_(last)))
             if wait.text == cards[wait.task_id].waiting_reason}
    current = {key: wait for key, wait in waits.items() if wait.fencing_token == cards[key].fencing_token}
    carried = await carried_events(s, [cards[key] for key in waits.keys() - current.keys()], "waiting")
    return {**current, **{key: wait for key, wait in carried.items() if wait.id == waits[key].id}}


async def carried_events(s: AsyncSession, rows: list[RoomTaskRow], kind: str) -> dict[str, RoomTaskEventRow]:
    """Only a watchdog cleanup at the current fence may carry an explicitly witnessed event forward."""
    if not rows:
        return {}
    event = RoomTaskEventRow
    keys = [(row.task_id, row.fencing_token) for row in rows]
    markers = await s.scalars(select(event).where(
        event.room == rows[0].room, tuple_(event.task_id, event.fencing_token).in_(keys),
        event.kind == "watchdog_action", event.agent == "watchdog", event.source_kind == SERVICE,
        event.data["action"].as_string() == WAIT_PIN_CLEARED,
    ).order_by(event.id))
    current = {marker.task_id: marker for marker in markers}
    linked = {marker.data["carried"][kind]: marker for marker in current.values()
              if marker.data.get("previous_fence") == marker.fencing_token - 1
              and isinstance(marker.data.get("carried"), dict)
              and type(marker.data["carried"].get(kind)) is int}
    if not linked:
        return {}
    originals = await s.scalars(select(event).where(event.id.in_(linked), event.room == rows[0].room,
                                                    event.kind == kind))
    return {old.task_id: old for old in originals
            if old.task_id == linked[old.id].task_id and old.id < linked[old.id].id
            and old.fencing_token == linked[old.id].fencing_token - 1}


async def _wait_event(s: AsyncSession, row: RoomTaskRow) -> RoomTaskEventRow | None:
    return (await wait_events(s, [row])).get(row.task_id)


async def awaited_finished(s: AsyncSession, row: RoomTaskRow) -> bool:
    """A marked card finished after this wait began. The caller checks that every dependency is done."""
    if not (awaited := awaited_cards(row)) or (wait := await _wait_event(s, row)) is None:
        return False
    event = RoomTaskEventRow
    last = await s.scalar(select(func.max(event.id)).where(
        event.room == row.room, event.task_id.in_(awaited), event.kind == "done"))
    return last is not None and last > wait.id


async def awaited_answered(s: AsyncSession, row: RoomTaskRow) -> bool:
    """The one marked question was asked in this lease before the wait and answered after the wait began."""
    marked = _marked(row.waiting_reason, QUESTION)
    if len(marked) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", marked[0]) or row.waiting_decision_owner:
        return False
    if (wait := await _wait_event(s, row)) is None:
        return False
    qid, event = int(marked[0]), RoomTaskEventRow
    question = await s.get(RoomTaskQuestionRow, qid)
    if question is None or (question.room, question.task_id, question.status) != (row.room, row.task_id, "answered"):
        return False
    about = select(func.max(event.id)).where(
        event.room == row.room, event.task_id == row.task_id, event.data["qid"].as_integer() == qid)
    asked = await s.scalar(about.where(event.kind == "question", event.agent == wait.agent,
                                       event.fencing_token == wait.fencing_token))
    answered = await s.scalar(about.where(event.kind == "answered"))
    return asked is not None and answered is not None and asked < wait.id < answered


async def awaited_checks(s: AsyncSession, rows: list[RoomTaskRow]) -> dict[str, CiCheck]:
    """The checks that the server tied to the waits the cards of one room have now."""
    return {key: CiCheck(**stored) for key, wait in (await wait_events(s, rows)).items()
            if (stored := (wait.data or {}).get("ci"))}


async def awaited_ci(s: AsyncSession, row: RoomTaskRow) -> CiCheck | None:
    return (await awaited_checks(s, [row])).get(row.task_id)


async def _named(s: AsyncSession, row: RoomTaskRow, words: set[str]) -> dict[str, str]:
    task = RoomTaskRow
    found = await s.execute(select(task.task_id, task.status).where(
        task.room == row.room, task.task_id.in_(words - {row.task_id}), visible(task.room, task.task_id),
    ).order_by(task.task_id))
    return {card.task_id: card.status for card in found}


async def wait_hint(s: AsyncSession, row: RoomTaskRow) -> str | None:
    """How the holder has to write the wait for it to end with its event."""
    if claim_target(row.waiting_reason):
        return None
    if marked := set(_marked(row.waiting_reason, DEPENDS)):
        if loose := sorted(marked - set(row.depends_on or [])):
            return (f"Метка называет {', '.join(loose)}, но в depends_on карточки этого номера нет. "
                    "Добавьте его туда, иначе ожидание кончится только по сроку.")
        found = await _named(s, row, marked)
        if found and all(status == "done" for status in found.values()):
            return f"Карточка {', '.join(found)} уже закончена. Проверьте, нужно ли ещё ждать."
        return None
    if _marked(row.waiting_reason, QUESTION):
        return None
    words = {word.rstrip("._-") for word in _WORD.findall(row.waiting_reason or "")}
    found = await _named(s, row, words | {row.waiting_decision_owner or ""})
    if live := [key for key, status in found.items() if status not in FINAL_STATUSES]:
        return (f"Ожидание кончится только по сроку. Если ждёте лишь карточку и больше ничего, начните причину "
                f"с метки depends_on={live[0]} и внесите этот номер в depends_on.")
    q = RoomTaskQuestionRow
    qid = await s.scalar(select(func.max(q.qid)).where(
        q.room == row.room, q.task_id == row.task_id, q.status == "open"))
    if qid is not None and not row.waiting_decision_owner:
        return (f"Ожидание кончится только по сроку. Если ждёте лишь ответ на вопрос {qid}, "
                f"начните причину с метки question={qid}.")
    return None
