"""Pure rule: may a letter be marked read after its saved decision. Any doubt means no."""
from __future__ import annotations

import re

from vera_shared.ingest.gmail_mark_read import BULK_REASONS

from dashboard.console.inbox import markers, security
from dashboard.console.inbox import routing_gate as gate
from dashboard.console.inbox.policy import Row, visible, work

_LOW = 50
_QUIET_REACTIONS = ("memory", "noise", "news", "notice", "no_action")
_OPEN = ("task_id", "question", "review", "clarification", "fallback", "handover", "pm_preparing",
         "answer_unresolved", "security", "project_rule")
_TOPICS = frozenset({"финансы", "должники", "зарплата", "найм", "документы", "виза"})
# A query string in a link is not a question to the owner.
_URL = re.compile(r"https?://\S+", re.I)
_SENSITIVE = re.compile(
    r"[$€₫₽₴]|оплат|плат[её]ж|сч[её]т|квитанц|чек\b|списан|задолж|долг|тариф|invoice|payment|receipt|billing|"
    r"charged|subscription|refund|"
    r"безопасност|парол|код (?:подтвержд|доступа)|вход в|войти|подозрительн|взлом|security|password|"
    r"sign.?in|log.?in|verification|one.time|\bcode\b|\botp\b|2fa|"
    r"ваканс|резюме|собеседован|отклик|vacanc|resume|\bcv\b|interview|hiring|\bjob|career|recruit|"
    r"договор|контракт|документ|виза|паспорт|налог|штраф|истека|до \d{1,2}[ ./]|"
    r"contract|agreement|document|visa|passport|\btax|expir|until|renew", re.I)


def _final(receipt: Row) -> bool:
    reaction = receipt.get("dispatcher_reaction")
    return (receipt.get("decision") in ("memory", "noise")
            and reaction in (None, "no_action", "spam")
            # A routine letter the agent wanted to ask about is closed without a question.
            and (receipt.get("reaction") in _QUIET_REACTIONS
                 or receipt.get("reaction") == "ask" and reaction == "no_action")
            and not any(receipt.get(key) for key in _OPEN))


def _low(value: object) -> bool:
    return type(value) is int and 0 <= value < _LOW


def _bulk(value: object) -> bool:
    """The ingestor writes a list of reasons; anything else is not proof of a mailing."""
    return (isinstance(value, list) and bool(value)
            and all(isinstance(reason, str) and reason in BULK_REASONS for reason in value))


def may_mark_read(row: Row, receipt: Row | None) -> bool:
    """True only for an incoming bulk Gmail letter with a final, quiet, low decision."""
    meta, triage = row.get("meta"), row.get("triage")
    if row.get("source") != "gmail" or not receipt or not meta or not triage:
        return False
    signals, topics, content = triage.get("signals"), triage.get("topics"), row.get("content")
    # An offer, an event or a decision may be of use to the owner: only plain news passes.
    if (not isinstance(signals, list)
            or not all(isinstance(s, dict) and s.get("type") == "news" for s in signals)
            or not isinstance(topics, list) or not content or not meta.get("subject")
            or meta.get("attachment_names")):
        return False
    if not (_bulk(meta.get("bulk")) and meta.get("direction") == "received" and _final(receipt)
            and _low(row.get("importance")) and _low(receipt.get("importance"))):
        return False
    subject = _URL.sub(" ", str(meta["subject"]))
    plain = {**row, "content": _URL.sub(" ", content), "meta": {**meta, "subject": subject}}
    text = f"{subject}\n{plain['content']}"
    return (visible(plain) and not work(plain, set()) and gate.is_simple(plain)
            and not _TOPICS & {str(t).casefold() for t in topics}
            and not any(pattern.search(subject) for pattern, _ in security.SUBJECTS)
            and not markers.refs(text) and not _SENSITIVE.search(text))
