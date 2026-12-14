"""Pure matching of one new incoming Telegram message against the owner's rules."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from vera_shared.db.react_rules import ACTIONS, Rule

__all__ = ["ACTIONS", "Incoming", "incoming_from_event", "marked_chat_id", "match",
           "stored_chat_ids"]
# Telethon's marked peer ids: user id as is, basic group -id, channel/supergroup -(10**12 + id).
_CHANNEL_SHIFT = 10**12


@dataclass(frozen=True)
class Incoming:
    event_id: int
    chat_id: int
    chat_kind: str
    chat_title: str
    sender_id: int | None
    sender_name: str
    text: str
    at: datetime
    direction: str


def _body(content: str) -> str:
    # The userbot prefixes a header (Author/From/Chat/Date/Direction) and "---".
    head, sep, body = content.partition("\n---\n")
    return body if sep else content


def marked_chat_id(meta: dict[str, Any]) -> int | None:
    """One id per chat, as dialog.id: live rows store the raw entity id, backfill the marked one."""
    raw = meta.get("chat_id")
    if not isinstance(raw, int) or isinstance(raw, bool):
        return None
    if raw < 0:
        return raw
    chat_type = meta.get("chat_type") or ""
    if chat_type in ("chat", "chatfull"):
        return -raw
    if chat_type.startswith("channel"):
        return -(_CHANNEL_SHIFT + raw)
    if chat_type == "user" or meta.get("chat_kind") == "private":
        return raw
    return None


def stored_chat_ids(marked: int) -> tuple[str, ...]:
    """Both spellings a chat may have in events.metadata (marked, and raw from the live path)."""
    if marked <= -_CHANNEL_SHIFT:
        return (str(marked), str(-marked - _CHANNEL_SHIFT))
    if marked < 0:
        return (str(marked), str(-marked))
    return (str(marked),)


def incoming_from_event(event: Any) -> Incoming | None:
    """Only received Telegram messages; everything else (own, other sources) is None."""
    meta = event.metadata_ or {}
    if event.source != "telegram" or meta.get("direction") != "received":
        return None
    chat_id = marked_chat_id(meta)
    if chat_id is None:
        return None
    return Incoming(event_id=event.id, chat_id=chat_id, chat_kind=meta.get("chat_kind") or "",
                    chat_title=meta.get("chat_title") or "", sender_id=meta.get("sender_id"),
                    sender_name=meta.get("author_label") or "",
                    text=_body(event.content_text or ""), at=event.occurred_at,
                    direction="received")


def _in_window(rule: Rule, at: datetime) -> bool:
    local = (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(ZoneInfo(rule.tz))
    if rule.weekdays and local.weekday() not in rule.weekdays:
        return False
    start, end = rule.hour_from, rule.hour_to
    if start is None or end is None:
        return True
    hour = local.hour
    return start <= hour < end if start <= end else hour >= start or hour < end


def _matches(rule: Rule, item: Incoming) -> bool:
    if rule.chat_ids and item.chat_id not in rule.chat_ids:
        return False
    if rule.sender_ids and item.sender_id not in rule.sender_ids:
        return False
    if rule.chat_kinds and item.chat_kind not in rule.chat_kinds:
        return False
    if rule.keywords and not any(k in item.text.lower() for k in rule.keywords):
        return False
    return _in_window(rule, item.at)


def match(rules: list[Rule], item: Incoming) -> Rule | None:
    """First enabled rule by (priority, id); None means stay silent."""
    for rule in sorted(rules, key=lambda r: (r.priority, r.id)):
        if rule.enabled and _matches(rule, item):
            return rule
    return None
