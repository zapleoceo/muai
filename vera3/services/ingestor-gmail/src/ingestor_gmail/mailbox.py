"""Состояние ящика в памяти (`Mailbox`) и кэш OAuth-доступа к нему.

Один `Mailbox` на аккаунт держит `poller.schedule`; восстановление курсора от
этого объекта не зависит.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic

from vera_shared.crypto import decrypt
from vera_shared.db.models_sources import GmailAccountRow

from ingestor_gmail.gmail_api import refresh_access
from ingestor_gmail.quarantine import BadLetter


@dataclass
class Mailbox:
    """In-memory state only. Cursor recovery never depends on this object."""
    credential: str = field(default="", repr=False)
    access: str = field(default="", repr=False)
    expires: float = 0
    failures: int = 0
    retry_at: float = 0
    reconcile_at: float = 0
    task: asyncio.Task | None = None
    letters: dict[str, BadLetter] = field(default_factory=dict)
    #: Where to read history from while a letter holds the stored cursor after a full listing.
    cursor: str = ""


async def _access_token(acc: GmailAccountRow, box: Mailbox) -> str:
    if box.access and monotonic() < box.expires:
        return box.access
    token = await refresh_access(decrypt(acc.refresh_token_enc))
    box.access = token["access_token"]
    box.expires = monotonic() + max(0, int(token.get("expires_in", 0)) - 60)
    return box.access
