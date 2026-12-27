"""Pure rule: may a letter be marked read after its saved decision. Any doubt means no."""
from __future__ import annotations

import re

from vera_shared.ingest.gmail_mark_read import BULK_REASONS

from dashboard.console.inbox import security
from dashboard.console.inbox.ci import ci_notice
from dashboard.console.inbox.policy import Row, visible, work

_LOW = 50
_QUIET_REACTIONS = ("memory", "noise", "news", "notice", "no_action", "ci")
OPEN = ("task_id", "question", "review", "clarification", "fallback", "handover", "pm_preparing",
        "answer_unresolved", "security", "project_rule", "low_confidence")
# Money, documents: the owner reads these himself.
_TOPICS = frozenset({"финансы", "должники", "зарплата", "документы", "виза"})
_URL = re.compile(r"https?://\S+", re.I)
# "Run failed: workflow - branch (sha)". A title written by a person ends with "(Issue #N)" and the like.
RUN_SUBJECT = re.compile(r"\[[^\]]+\] (?:PR )?[Rr]un failed(?: at startup)?: .+ - .+ \([0-9a-f]{7}\)")
# Judged by the subject only: footers of every mailing speak of passwords, prices and terms.
_SENSITIVE = re.compile(
    r"[$€₫₽₴]|оплат|плат[её]ж|сч[её]т|квитанц|чек\b|списан|задолж|долг|тариф|invoice|payment|receipt|billing|"
    r"charged|subscription|refund|"
    r"безопасност|парол|код\b|вход[ае]?\b|войти|подозрительн|взлом|security|password|"
    r"sign(?:ed)?.?in|log(?:ged)?.?in|verification|one.time|\bcode\b|\botp\b|2fa|"
    r"договор|контракт|документ|виза|паспорт|налог|штраф|истека|до \d{1,2}[ ./]|"
    r"contract|agreement|document|visa|passport|\btax|expir|until|renew", re.I)


def sensitive(row: Row) -> bool:
    """Money, documents, dates or sign-in in the subject, the text or the topics of an input of any source."""
    text = _URL.sub(" ", f"{(row.get('meta') or {}).get('subject') or ''} {row.get('content') or ''}")
    topics = (row.get("triage") or {}).get("topics") or []
    return bool(_SENSITIVE.search(text) or _TOPICS & {str(topic).casefold() for topic in topics}
                or any(pattern.search(text) for pattern, _ in security.SUBJECTS))


def _final(receipt: Row) -> bool:
    reaction = receipt.get("dispatcher_reaction")
    return (receipt.get("decision") in ("memory", "noise")
            and reaction in (None, "no_action", "spam")
            # The owner closed a reply prompt, not the source letter. A queued mark-read
            # preparation must not interpret that narrower decision as permission.
            and "reply_dismissal" not in receipt
            # A routine letter the agent wanted to ask about is closed without a question.
            and (receipt.get("reaction") in _QUIET_REACTIONS
                 or receipt.get("reaction") == "ask" and reaction == "no_action")
            and not any(receipt.get(key) for key in OPEN))


def _bulk(value: object) -> bool:
    """The ingestor writes a list of reasons; anything else is not proof of a mailing."""
    return (isinstance(value, list) and bool(value)
            and all(isinstance(reason, str) and reason in BULK_REASONS for reason in value))


def _low(value: object) -> bool:
    return type(value) is int and 0 <= value < _LOW


def _plain_news(row: Row) -> bool:
    """A mailing without a request, an anomaly, money, documents or sign-in in it."""
    meta, triage = row["meta"], row["triage"]
    signals, topics = triage.get("signals"), triage.get("topics")
    if not isinstance(signals, list) or not isinstance(topics, list) or not row.get("content"):
        return False
    subject = _URL.sub(" ", str(meta["subject"]))
    return (_bulk(meta.get("bulk")) and _low(row.get("importance"))
            and triage.get("needs_action") is False
            and all(isinstance(s, dict) and s.get("type") in ("news", "offer", "event")
                    for s in signals)
            and not _TOPICS & {str(t).casefold() for t in topics}
            and not any(pattern.search(subject) for pattern, _ in security.SUBJECTS)
            and not _SENSITIVE.search(subject))


def may_mark_read(row: Row, receipt: Row | None) -> bool:
    """True for an incoming Gmail letter the triage has finally found unimportant."""
    meta = row.get("meta")
    if (row.get("source") != "gmail" or row.get("status") != "done" or not receipt
            or not meta or not row.get("triage") or not meta.get("subject")
            or meta.get("direction") != "received" or meta.get("attachment_names")
            or not _final(receipt)):
        return False
    # A link to somebody's page is not the owner's work.
    plain = {**row, "content": _URL.sub(" ", str(row.get("content") or ""))}
    if not visible(plain) or work(plain, set()):
        return False
    # A failed run is nobody's letter. One the Office has checked is admitted by mark_read_ci.
    failed_run = ci_notice(row) and RUN_SUBJECT.fullmatch(str(meta["subject"]).strip())
    return bool(failed_run) or _plain_news(row)
