"""Who wrote an input: a mailing, a broadcast channel, a bot or a service address, as opposed to a person."""
from __future__ import annotations

from email.utils import parseaddr

from vera_shared.knowledge.sift import SERVICE_SENDER

from dashboard.console.inbox.policy import Row

_KINDS = ("notification", "digest", "summary", "service")
_BOT = ("is_bot", "sender_is_bot")


def _on(value: object) -> bool:
    return value is True or str(value).lower() == "true"


def is_automated(row: Row) -> bool:
    """Only an explicit mark of the source counts. Everything else may be a live person."""
    meta = row.get("meta") or {}
    if meta.get("author_role") == "self":
        return False
    if any(_on(meta.get(flag)) for flag in _BOT) or (
            row.get("source") == "telegram" and str(meta.get("sender_username") or "").casefold().endswith("bot")):
        return True
    if meta.get("in_reply_to") or meta.get("reply_to_msg_id"):
        # An answer in a mailing list, a channel or a tracker is written by a person, maybe to the owner.
        return False
    if meta.get("bulk") or meta.get("kind") in _KINDS or _on(meta.get("notification")):
        return True
    if row.get("source") == "gmail":
        return SERVICE_SENDER.search(parseaddr(str(meta.get("from") or ""))[1]) is not None
    return row.get("source") == "telegram" and meta.get("chat_kind") == "channel"
