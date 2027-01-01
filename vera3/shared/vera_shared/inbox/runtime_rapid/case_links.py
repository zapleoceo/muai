"""Evidence-based links within one conversation, never topic-label similarity."""
from __future__ import annotations

import re
from email.utils import getaddresses

from vera_shared.inbox.contracts import Row
from vera_shared.inbox.runtime_rapid import context
from vera_shared.ingest.envelope import parse_content
from vera_shared.ingest.quotes import strip_quoted

_SCOPE = ("sender_id", "telegram_slot", "whatsapp_slot", "thread_id", "message_thread_id")
# Only the author's own explicit continuation, not a phrase in the quoted prior message.
_CONTINUATION = re.compile(
    r"^(?:(?:уточнение|дополнение|продолжение)\s+(?:к|по)\s+(?:(?:этой|той|этому|тому)\s+же)\s+"
    r"(?:карточке|задаче|вопросу|просьбе)|(?:follow.up|clarification|update)\s+(?:to|on|for)\s+"
    r"(?:the|this)\s+same\s+(?:request|task|case|question))\b", re.I)


def _topics(row: Row) -> set[str]:
    values = (row.get("triage") or {}).get("topics")
    if not isinstance(values, list):
        return set()
    return {value.strip().casefold() for value in values if isinstance(value, str) and value.strip()}


def mail_addresses(value: object) -> set[str]:
    if not isinstance(value, str):
        return set()
    return {address.casefold() for _, address in getaddresses([value])
            if "@" in address and not any(char.isspace() for char in address)}


def mail_sender(meta: Row) -> str | None:
    addresses = mail_addresses(meta.get("from"))
    return next(iter(addresses)) if len(addresses) == 1 else None


def mail_id(meta: Row, key: str) -> str | None:
    # gmail_thread clips headers at 300 characters: a clipped or multi-ID value isn't exact.
    value = meta.get(key)
    return (value if isinstance(value, str) and 0 < len(value) < 300
            and not any(char.isspace() for char in value) else None)


def _thread_scope(left: Row, right: Row) -> bool:
    a, b = left.get("meta") or {}, right.get("meta") or {}
    if (context.thread(left) != context.thread(right)
            or not all(a.get(key) == b.get(key) for key in _SCOPE)):
        return False
    if left.get("source") != "gmail":
        return True
    # Gmail's provider thread id belongs to a mailbox; a thread alone doesn't establish participants.
    sender = mail_sender(a)
    recipients = mail_addresses(a.get("to"))
    account = str(left.get("account") or "").casefold()
    return bool(account and a.get("thread_id") and a.get("direction") == b.get("direction") == "received"
                and sender and sender == mail_sender(b) and account in recipients
                and recipients == mail_addresses(b.get("to")))


def same_scope(left: Row, right: Row) -> bool:
    topics, other = _topics(left), _topics(right)
    return _thread_scope(left, right) and not (topics and other and topics != other)


def _mail_reply(left: Row, right: Row) -> bool:
    if not _thread_scope(left, right):
        return False
    a, b = left.get("meta") or {}, right.get("meta") or {}
    older, child = (left, right) if mail_id(a, "message_id") and (
        mail_id(a, "message_id") == mail_id(b, "in_reply_to")) else (right, left)
    old_meta, child_meta = older.get("meta") or {}, child.get("meta") or {}
    parent = mail_id(old_meta, "message_id")
    if not parent or parent != mail_id(child_meta, "in_reply_to") or not mail_id(child_meta, "message_id"):
        return False
    topics, other = _topics(older), _topics(child)
    if topics and topics == other:
        return True
    # A model can label the quoted history as another topic. Only the direct scoped link
    # AND the fresh author's explicit same-case continuation override label disagreement.
    fresh = strip_quoted(parse_content(child.get("content")).body)
    return bool(_CONTINUATION.match(fresh))


def reply_link(left: Row, right: Row) -> bool:
    """A direct reply with known consistent topic, or an explicit Gmail same-case continuation."""
    if left.get("source") == "gmail":
        return _mail_reply(left, right)
    topics = _topics(left)
    if (left.get("source") != "telegram" or not same_scope(left, right)
            or not topics or topics != _topics(right)):
        return False
    a, b = left.get("meta") or {}, right.get("meta") or {}
    message = a.get("msg_id")
    parent = b.get("reply_to_msg_id")
    reverse_message, reverse_parent = b.get("msg_id"), a.get("reply_to_msg_id")
    return ((message is not None and parent is not None and str(message) == str(parent))
            or (reverse_message is not None and reverse_parent is not None
                and str(reverse_message) == str(reverse_parent)))
