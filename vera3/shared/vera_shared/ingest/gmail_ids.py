"""Mailbox-scoped keys for events. Gmail endpoints still need the original id."""
from __future__ import annotations

import hashlib


def event_key(account: str, mid: str) -> str:
    scope = hashlib.sha256(account.casefold().encode()).hexdigest()[:24]
    return f"g:{scope}:{mid}"


def message_id(account: str, key: str) -> str:
    if ":" not in key:
        return key  # existing events
    mid = key.rsplit(":", 1)[1]
    return mid if key == event_key(account, mid) else ""
