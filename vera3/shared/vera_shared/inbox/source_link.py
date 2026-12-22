"""Owner-only permalinks from provider identifiers. Never use links from message text."""
from __future__ import annotations

import re
from urllib.parse import quote

from vera_shared.db.models import EventRow
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.ingest.gmail_ids import message_id
from vera_shared.ingest_policy import is_ignored_chat, is_ignored_sender
from vera_shared.projects.rules import is_owner
from vera_shared.telegram_accounts import telegram_account
from vera_shared.telegram_peer import marked_chat_id

_MAILBOX = re.compile(
    r"[A-Za-z0-9_.+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)


def visible_source(event: EventRow) -> bool:
    """Apply the incoming-message visibility rules before disclosing either link."""
    meta = event.metadata_ or {}
    if (not event.triage_status or event.triage_status == HIDDEN_STATUS
            or not isinstance(meta, dict) or meta.get("direction") in ("sent", "outgoing")
            or meta.get("author_role") == "self" or meta.get("from_me")):
        return False
    if event.source != "telegram":
        return True
    names = (meta.get("sender_username"), meta.get("chat_username"), meta.get("chat_title"))
    return (all(n is None or isinstance(n, str) for n in names)
            and not is_owner(meta.get("sender_id")) and not is_ignored_sender(names[0])
            and not is_ignored_chat(names[1], names[2]))


def source_link(event: EventRow) -> str | None:
    """Use only for delivery to the owner. The Gmail URL contains their mailbox."""
    if not visible_source(event):
        return None
    key, account = event.source_event_id, event.account
    if not isinstance(key, str) or not isinstance(account, str):
        return None
    if event.source == "gmail":
        if not _MAILBOX.fullmatch(account):
            return None
        mid = message_id(account, key)
        if not re.fullmatch("[0-9a-f]{1,16}", mid):
            return None
        return f"https://mail.google.com/mail/?authuser={quote(account, safe='')}#all/{mid}"
    if event.source != "telegram":
        return None
    meta = event.metadata_ or {}
    slot = meta.get("telegram_slot", "primary")
    if not isinstance(slot, str):
        return None
    try:
        if telegram_account(slot) != account:
            return None
    except ValueError:
        return None
    if meta.get("chat_type") != "channel" or meta.get("chat_kind") not in ("channel", "group"):
        return None
    peer, msg = marked_chat_id(meta), meta.get("msg_id")
    if (peer is None or not 0 < -peer - 10**12 < 10**12
            or type(msg) is not int or not 0 < msg < 2**31):
        return None
    prefix = "tg" if slot == "primary" else account
    if key not in (f"{prefix}:{peer}:{msg}", f"{prefix}:{meta['chat_id']}:{msg}"):
        return None
    return f"https://t.me/c/{-peer - 10**12}/{msg}"
