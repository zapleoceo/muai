"""What is left of the removed code review (docs/office-qa.md): the kinds of its old events, the repositories of
a hand-in, the latest review event of a card and the pause check that hand-in and release share."""
from __future__ import annotations

import re
from typing import Literal, get_args

from sqlalchemy import select

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.room.owner_block import owner_wait, pause_state
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now


def _paused(row, label):
    """The author's own wait is not a pause."""
    return (row.pending_handoff_to or label.owner_paused or label.question_with
            or label.state in ("needs_owner", "paused")
            or owner_wait(row) and (row.waiting_reason or row.waiting_until))


async def _guard(db, row):
    labels = await attention_map(db, [row], utc_naive_now())
    label = labels[row.room, row.task_id]
    # The label of an answered question hides a pause of the holder. The answer itself holds nothing.
    if _paused(row, label) or (
            label.state == "answered" and any((await pause_state(db, row.room, row.task_id)).values())):
        raise TaskBusy("Карточка приостановлена: пауза, передача или вопрос владельцу")
    if label.state == "answered" and await db.scalar(select(Event.id).join(
            Question, Event.data["qid"].as_integer() == Question.qid,
    ).where(Event.room == row.room, Event.task_id == row.task_id,
            Event.kind == "unblocked", Event.data["answer_replaced"].as_boolean().is_(True),
            Question.room == row.room, Question.task_id == row.task_id, Question.status == "answered",
    ).limit(1)):
        raise TaskBusy("Владелец изменил ответ после сдачи PR. Прочитайте новый ответ и сдайте результат повторно.")


async def held_by_question_only(db, row) -> bool:
    """An open question and nothing else: no pause, handoff or owner wait. It must not keep a deployed release."""
    label = (await attention_map(db, [row], utc_naive_now()))[row.room, row.task_id]
    return bool((label.state == "needs_owner" or label.question_with)
                and not (row.pending_handoff_to or label.owner_paused or owner_wait(row))
                and not any((await pause_state(db, row.room, row.task_id)).values()))


KINDS = ("qa_required", "qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed")

# Only projects with an active development route. Veranda has its own record-only rule.
SYSTEM_REPOS = {"muai": "muai", "vera": "muai", "вера": "muai", "aibroker": "AIbroker", "sniffer": "sniffer"}


def system_repo(project: str | None) -> str | None:
    return SYSTEM_REPOS.get((project or "").strip().casefold())


Repository = Literal["muai", "AIbroker", "sniffer", "veranda_my", "sim", "academy", "zapleo.com", "Webworms"]
REPOS = get_args(Repository)
SHA = re.compile("[0-9a-f]{40}")


async def latest(db, row):
    return await db.scalar(select(Event).where(Event.room == row.room, Event.task_id == row.task_id,
                           Event.kind.in_(KINDS)).order_by(Event.id.desc()).limit(1))
