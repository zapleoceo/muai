"""Local, opt-in notification preset. Message text never becomes a prompt or a reply."""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.react_rules import Rule
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.projects.rules import chat_key, match_context, project_from_query, project_key
from vera_shared.telegram_react import settings
from vera_shared.telegram_react.match import Incoming
from vera_shared.timeutil import utc_naive_now

# The normal rule's substring filter is only a cheap first pass.
KEYWORDS = ("срочн", "экстренно", "немедленно", "urgent", "asap")
_MARKER = (r"(?:срочно|срочный|срочная|срочное|срочные|срочную|срочной|срочного"
           r"|экстренно|немедленно|urgently|urgent|asap)")
_WORD = re.compile(rf"\b{_MARKER}\b", re.I)
_NEGATED = re.compile(
    rf"\b(?:не|нет|без|not|isn't|isn\u2019t|no|non)(?:[\s-]+(?:очень|так|so|that|really|very))?"
    rf"[\s-]+{_MARKER}\b", re.I)
_CALL = re.compile(r"\b(?:(?:пере|по|на|со)?звон\w*|набери|call|ring)\b", re.I)


def preset() -> dict:
    """Arguments for the ordinary set_rule API, never installed automatically."""
    return {"name": "Срочные личные сообщения", "action": "notify", "chat_kinds": ["private"],
            "keywords": list(KEYWORDS), "allow_llm": False, "instructions": settings.URGENT_PRIVATE}


def urgent_text(text: str) -> bool:
    return _WORD.search(_NEGATED.sub(" ", text)) is not None


def suggestion(text: str) -> str:
    """A small, fixed choice of replies. No commitments, quotation or external model."""
    call = _CALL.search(text)
    if not re.search("[а-яё]", text, re.I):  # noqa: RUF001
        return ("I saw your message. When would be a good time to call?" if call else
                "I saw your message. What do you need first, and by when?")
    if call:
        return "Вижу сообщение. Когда удобно созвониться?"
    return "Вижу, что срочно. Что нужно в первую очередь и к какому времени?"


async def personal(chat_id: int, text: str) -> bool:
    if project_from_query(text) == "itstep" or match_context(text) == "itstep":
        return False
    m = ProjectMembershipRow
    async with get_session() as db:
        return await db.scalar(select(m.key).where(
            m.kind == "chat", m.project == "itstep", m.key == str(chat_key(chat_id)))) is None


def eligible(event: EventRow, item: Incoming, rule: Rule, owner_id: int) -> bool:
    """Require positive proof from live ingestion, never infer it from a stored username."""
    meta = event.metadata_ or {}
    mid = meta.get("msg_id")
    proof = meta.get("urgent_private_rule")
    now = utc_naive_now()
    return (
        rule.action == "notify" and not rule.allow_llm and rule.chat_kinds == ("private",)
        and type(proof) is int and proof == rule.id
        and event.account == "userbot" and event.triage_status != HIDDEN_STATUS
        and project_key(event.project) != "itstep"
        and item.direction == "received" and meta.get("author_role") == "counterparty"
        and item.chat_kind == "private" and meta.get("chat_type") == "user"
        and owner_id > 0 and item.chat_id > 0 and item.sender_id == item.chat_id != owner_id
        and type(mid) is int and mid > 0 and event.source_event_id == f"tg:{item.chat_id}:{mid}"
        and now - timedelta(minutes=5) <= item.at <= now + timedelta(seconds=30)
        and urgent_text(item.text)
    )
