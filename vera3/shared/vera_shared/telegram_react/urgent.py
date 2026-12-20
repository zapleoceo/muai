"""Local, opt-in notification preset. Message text never becomes a prompt or a reply."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.react_context import ChatLine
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
BURST = timedelta(minutes=2)
QUESTION_WINDOW = timedelta(minutes=30)
CONTEXT_LINES = 20
_TIME = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
_REQUEST = re.compile(
    r"\b(?:перезвони(?:те)?|позвони(?:те)?|набери(?:те)?|ответь(?:те)?|подтверди(?:те)?"
    r"|пришли(?:те)?|проверь(?:те)?|помоги(?:те)?|сделай(?:те)?"
    r"|(?:call|ring|reply|confirm) me|please (?:call|reply|confirm))\b", re.I)
_CONFIRM = re.compile(r"\b(?:подтверди(?:те)?|подходит ли|confirm|does that work)\b", re.I)
_CAN = re.compile(r"\b(?:смогу|успею|буду|I can|I will be there)\b", re.I)


def preset() -> dict:
    """Arguments for the ordinary set_rule API, never installed automatically."""
    return {"name": "Срочные личные сообщения", "action": "notify", "chat_kinds": ["private"],
            "keywords": list(KEYWORDS), "allow_llm": False, "instructions": settings.URGENT_PRIVATE}


def urgent_text(text: str) -> bool:
    return _WORD.search(_NEGATED.sub(" ", text)) is not None


def directed_urgency(text: str) -> bool:
    """A request with urgency in its own clause, or after a standalone urgency marker."""
    marker_only = False
    for part in re.split(r"[.!?;\n]+", text):
        clean = part.strip()
        if not clean:
            continue
        if _REQUEST.search(clean) and (marker_only or urgent_text(clean)):
            return True
        marker_only = _WORD.fullmatch(clean) is not None
    return False


@dataclass(frozen=True)
class DialogReply:
    question: bool
    event_ids: tuple[int, ...]
    summary: str | None = None


def dialog_reply(lines: list[ChatLine], event_id: int) -> DialogReply:
    """Read the owner's recent question and the counterpart's consecutive reply."""
    at = next((i for i, line in enumerate(lines) if line.event_id == event_id), None)
    if at is None or lines[at].own or (stamp := lines[at].at) is None:
        return DialogReply(False, (event_id,))
    start, end = at, at + 1
    while start > 0 and (previous := lines[start - 1]).at is not None and not previous.own \
            and stamp - previous.at <= BURST:
        start -= 1
    while end < len(lines) and (following := lines[end]).at is not None and not following.own \
            and following.at - stamp <= BURST:
        end += 1
    previous = lines[start - 1] if start else None
    question = (previous is not None and previous.own and "?" in previous.text
                and previous.at is not None and timedelta(0) <= stamp - previous.at <= QUESTION_WINDOW)
    batch = lines[start:end]
    ids = tuple(line.event_id for line in batch if line.event_id is not None)
    text = "\n".join(line.text for line in batch)
    times = list(dict.fromkeys(_TIME.findall(text)))
    if not question or len(times) != 1:
        return DialogReply(question, ids)
    summary = f"Сможет в {times[0]}." if _CAN.search(text) else f"Указанное время — {times[0]}."
    if _CONFIRM.search(text):
        summary += " Просит подтвердить, подходит ли время."
    return DialogReply(True, ids, summary)


def suggestion(text: str) -> str:
    """A small, fixed choice of replies. No commitments, quotation or external model."""
    call = _CALL.search(text)
    if not re.search("[а-яё]", text, re.I):  # noqa: RUF001
        if _TIME.search(text):
            return "Thanks, I saw the time you mentioned."
        return ("I saw your message. When would be a good time to call?" if call else
                "I saw your message. What do you need first, and by when?")
    if _TIME.search(text):
        return "Спасибо, время увидел."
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
