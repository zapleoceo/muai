"""Evidence-based links within one conversation, never topic-label similarity."""
from __future__ import annotations

from vera_shared.inbox.contracts import Row
from vera_shared.inbox.runtime_rapid import context

_SCOPE = ("sender_id", "telegram_slot", "whatsapp_slot", "thread_id", "message_thread_id")


def _topics(row: Row) -> set[str]:
    values = (row.get("triage") or {}).get("topics")
    if not isinstance(values, list):
        return set()
    return {value.strip().casefold() for value in values if isinstance(value, str) and value.strip()}


def same_scope(left: Row, right: Row) -> bool:
    a, b = left.get("meta") or {}, right.get("meta") or {}
    topics, other = _topics(left), _topics(right)
    return (context.thread(left) == context.thread(right)
            and all(a.get(key) == b.get(key) for key in _SCOPE)
            and not (topics and other and topics != other))


def reply_link(left: Row, right: Row) -> bool:
    """A reply and consistent known topic are required together; neither alone proves a case."""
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
