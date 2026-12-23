"""PM_ENGINE decides who works as PM: off, the default, keeps the old queue; on starts the role of the engine.
drain is the step between them: both sides finish what they have and take nothing new.

The bot, the dashboard and mcp read the variable, and during a rollout their values may differ. So it only decides
who takes new work. Who has a started turn is stored in the database: `engine` in the brief, the mark of a question.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, ScalarSelect, String, and_, cast, func, literal, or_, select

from vera_shared.db.models_room import RoomMessageRow as Reply
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.voice_help.policy import AGENT as VOICE

PM = "pm"  # `answered_by` of the role. Never counts as the owner.
#: Answers with the force of the owner or of an outside customer: `voice_help.attest` and `office.intake_answer`.
_OTHER = ("owner", "dot-attested")
_CUSTOMER = "svc-"
MARK = "office_pm_question"  # who has the question now, one document per qid
DELIVERY = "office_tg_question"  # the bot has claimed the question for the owner
WITH_PM, WITH_PRIVATE, WITH_OWNER = "pm", "private", "owner"
WITH_JIRA = "jira"  # nobody in Office, see `question_route.jira_only`. Never stored in a mark
#: How the holders are named on the board.
HELPERS = {WITH_PM: "PM", WITH_PRIVATE: "Duet и Dot", WITH_JIRA: "Jira"}
#: Who acts for the owner in Room: the principal and the name in a message.
PRIVATE_RECIPIENTS = {"claude-duet": "Дуэт", "dot": "DOT"}
#: The status of a reply that confirms the need for the owner, and of the one whose text closes the question.
CONFIRMS, CLOSES = "blocked", "done"
_REQUEST, _REPEAT = "pm-question-", "-2"
_BLANK = " \t\r\n\u00a0\u200b\ufeff"
REPEATED = "repeated_at"  # in the mark: Duet and DOT were asked for the second time
#: PM passes the question on in this time, or the bot gives it to Duet and DOT. A stopped dashboard cannot hide it.
WINDOW = timedelta(minutes=3)
#: Duet and DOT are asked once more after this time.
PRIVATE_WINDOW = timedelta(minutes=10)


def _mode() -> str:
    return os.environ.get("PM_ENGINE", "off").strip().lower()


def enabled() -> bool:
    """The role works, at least on what it already has."""
    return _mode() in ("on", "drain")


def takes_new() -> bool:
    return _mode() == "on"


def stand_in(by: str | None) -> str | None:
    """Who answered instead of the owner, as shown to people. None: the owner, a confirmed voice or a customer."""
    if not by or by in _OTHER or by.startswith(_CUSTOMER):
        return None
    return "PM" if by == PM else by


def holder(state: str | None, asked_by: str, told: bool) -> str:
    """The same rule as `owner_turn` for one open question: who has it now.

    told: the need for the owner is confirmed, or he already has the message.
    """
    if told or state == WITH_OWNER or asked_by == VOICE:
        return WITH_OWNER
    return state or (WITH_PM if enabled() else WITH_PRIVATE)


def mark_of(mark: Any) -> ColumnElement[bool]:
    """Join condition for the mark of a question."""
    return and_(mark.kind == MARK, mark.id == cast(Question.qid, String))


def private_until(now: datetime) -> str:
    """The deadline is stored in the mark, so it survives a restart of the dashboard and of the bot."""
    return (now + PRIVATE_WINDOW).isoformat(timespec="seconds")


def request_id(qid: int, principal: str, *, repeat: bool = False) -> str:
    """The message that asks Duet or DOT to settle a question."""
    return f"{_REQUEST}{qid}-{principal}{_REPEAT if repeat else ''}"


def asks_curator(message_id: str | None) -> bool:
    """A reply to this message may decide who gets a question, so its author is checked."""
    return bool(message_id and message_id.startswith(_REQUEST))


def question_of(message_id: str | None) -> int | None:
    """The question that the request is about."""
    qid = (message_id or "").removeprefix(_REQUEST).partition("-")[0] if asks_curator(message_id) else ""
    return int(qid) if qid.isdecimal() else None


def confirmation() -> ScalarSelect[Any]:
    """The reply that says that the work cannot go on without the owner, and why: status=blocked with a reason.

    Only of Duet or DOT, not of the author of the question. Developers share the account of DOT, so `room_post` writes
    the verified session into a reply to a request and refuses the others."""
    own = literal(_REQUEST) + cast(Question.qid, String) + "-" + Reply.from_agent
    return (select(Reply.id).where(
        Reply.room == Question.room, Reply.task_id == Question.task_id,
        Reply.status == CONFIRMS, func.trim(Reply.body, _BLANK) != "",
        Reply.from_agent.in_(PRIVATE_RECIPIENTS), Reply.from_agent != Question.asked_by,
        or_(Reply.from_agent != "dot", Reply.from_session == "DOT"),
        or_(Reply.in_reply_to == own, Reply.in_reply_to == own + _REPEAT),
    ).order_by(Reply.id).limit(1).correlate(Question).scalar_subquery())


def owner_turn(mark: Any) -> ColumnElement[bool]:
    """The question goes to the owner now. Neither time nor a switched off PM is a reason."""
    # Never NULL: a question without a mark must also match the negation.
    return or_(func.coalesce(mark.body["state"].as_string(), "") == WITH_OWNER, Question.asked_by == VOICE,
               confirmation().is_not(None))


def sent_to_owner(delivery: Any) -> ColumnElement[bool]:
    """Join condition for the Telegram delivery of a question."""
    return and_(delivery.kind == DELIVERY, delivery.id == cast(Question.qid, String))
