"""PM_ENGINE decides who works as PM: off, the default, keeps the old queue; on starts the role of the engine.
drain is the step between them: both sides finish what they have and take nothing new.

The bot, the dashboard and mcp read the variable, and during a rollout their values may differ. So it only decides
who takes new work. Who has a started turn is stored in the database: `engine` in the brief, the mark of a question.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, String, and_, cast, or_

from vera_shared.db.models_room import RoomTaskQuestionRow as Question

PM = "pm"  # `answered_by` of the role. Never counts as the owner.
#: Answers with the force of the owner or of an outside customer: `voice_help.attest` and `office.intake_answer`.
_OTHER = ("owner", "dot-attested")
_CUSTOMER = "svc-"
MARK = "office_pm_question"  # who has the question now, one document per qid
DELIVERY = "office_tg_question"  # the bot has claimed the question for the owner
WITH_PM, WITH_PRIVATE, WITH_OWNER, CLOSED = "pm", "private", "owner", "closed"
#: How the holders are named on the board.
HELPERS = {WITH_PM: "PM", WITH_PRIVATE: "Duet и Dot"}
#: Who acts for the owner in Room: the principal and the name in a message.
PRIVATE_RECIPIENTS = {"claude-duet": "Дуэт", "dot": "DOT"}
#: PM answers in this time or the owner gets the question, so a stopped dashboard cannot hide it.
WINDOW = timedelta(minutes=3)
#: The same for a private matter or a dispute that waits for Duet or DOT.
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


def holder(state: str | None, until: str | None, asked_at: datetime, now: datetime) -> str:
    """The same rule as `owner_turn` for one open question: who has it now."""
    if state == WITH_PRIVATE:
        return WITH_PRIVATE if (until or "") > now.isoformat(timespec="seconds") else WITH_OWNER
    return WITH_PM if state in (None, WITH_PM) and asked_at > now - WINDOW else WITH_OWNER


def mark_of(mark: Any) -> ColumnElement[bool]:
    """Join condition for the mark of a question."""
    return and_(mark.kind == MARK, mark.id == cast(Question.qid, String))


def private_until(now: datetime) -> str:
    """The deadline is stored in the mark, so it survives a restart of the dashboard and of the bot."""
    return (now + PRIVATE_WINDOW).isoformat(timespec="seconds")


def owner_turn(mark: Any, now: datetime) -> ColumnElement[bool]:
    """The question goes to the owner now: it was passed on, or nobody before the owner answered in time."""
    state, until = mark.body["state"].as_string(), mark.body["until"].as_string()
    return or_(state == WITH_OWNER,
               and_(state == WITH_PRIVATE, until <= now.isoformat(timespec="seconds")),
               and_(Question.asked_at <= now - WINDOW, or_(mark.id.is_(None), state != WITH_PRIVATE)))


def sent_to_owner(delivery: Any) -> ColumnElement[bool]:
    """Join condition for the Telegram delivery of a question."""
    return and_(delivery.kind == DELIVERY, delivery.id == cast(Question.qid, String))
