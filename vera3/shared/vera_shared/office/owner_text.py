"""The plain text of a question for the owner. The bot asks for it, PM or the Advocate writes it, the bot sends it.

PM writes while it takes new work, otherwise the Advocate does (`office.advocate_text`). The question keeps its own
text for the executor. When nobody writes, or the writer is late, the owner still gets the question.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, String, and_, cast, or_

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.llm.broker_conn import broker_enabled
from vera_shared.office import pm_engine
from vera_shared.room.personal import is_personal
from vera_shared.voice_help.policy import AGENT as VOICE

KIND = "office_owner_text"  # one document per qid
WANTED, READY, FAILED = "wanted", "ready", "failed"
ADVOCATE = "advocate"  # `by` of a request that the Advocate writes. A request without it is for PM
WAIT = timedelta(minutes=5)  # then the question goes out in its own words
MAX_TITLE, MAX_TEXT = 80, 900


def text_of(item: Any) -> ColumnElement[bool]:
    """Join condition for the text of a question."""
    return and_(item.kind == KIND, item.id == cast(Question.qid, String))


def settled(item: Any, now: datetime) -> ColumnElement[bool]:
    """Nothing to wait for: not asked for yet, written, given up or late."""
    return or_(item.id.is_(None), item.body["state"].as_string() != WANTED,
               item.body["at"].as_string() <= (now - WAIT).isoformat())


def pm_writes(question: Question, task: Any) -> bool:
    """A voice request is already in the words of the owner. A personal card never reaches the model."""
    return pm_engine.takes_new() and question.asked_by != VOICE and not is_personal(task)


def advocate_writes(question: Question, task: Any) -> bool:
    """PM does not write, so the Advocate does. The same limits: no voice request, no personal card.

    Without the broker nobody can write, and the question goes out in its own words at once.
    """
    return (broker_enabled() and not pm_engine.takes_new() and question.asked_by != VOICE
            and not is_personal(task))


def wanted(question: Question, now: datetime, by: str | None = None) -> dict[str, Any]:
    """The request for the text, one document per question. by: `ADVOCATE`, or nothing for PM."""
    body: dict[str, Any] = {"id": str(question.qid), "qid": question.qid, "task_id": question.task_id,
                            "state": WANTED, "at": now.isoformat()}
    return {**body, "by": by} if by else body


def ready(item: Item | None) -> tuple[str, str] | None:
    if item is None or item.body["state"] != READY:
        return None
    return item.body["title"], item.body["text"]
