"""Один прогон ящика (`Sync`): история или полный листинг, письма по одному.

Каждое письмо сохраняется сразу; письмо со сбоем откладывает `quarantine.py`.
Курсор, который можно сохранить, возвращает `Sync.run`; сохраняет его
`mailbox_poll.poll_account`.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from time import monotonic

import httpx
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest import insert_events, sync_author_entities

from ingestor_gmail import gmail_api
from ingestor_gmail.attachments import apply_blocks, attachment_blocks, live_enabled
from ingestor_gmail.gmail_api import (
    HistoryExpired,
    fetch_full_messages,
    history_pages,
    list_pages,
    snapshot_id,
)
from ingestor_gmail.gmail_cursor import build_query, filter_new_ids
from ingestor_gmail.gmail_store import still_current
from ingestor_gmail.mailbox import Mailbox
from ingestor_gmail.message_parse import _correspondent_entity_of, _format_event
from ingestor_gmail.quarantine import BadLetter, is_letter_fault, quarantine_event

log = logging.getLogger("gmail")

# Предохранитель на прогон (не лимит выборки — идём по всем страницам до него).
MAX_PER_RUN = max(1, int(os.environ.get("GMAIL_MAX_PER_RUN", "500")))


@dataclass
class Sync:
    account: GmailAccountRow
    token: str = field(repr=False)
    inserted: int = 0
    processed: int = 0
    next_full: float = 0
    letters: dict[str, BadLetter] = field(default_factory=dict)
    fetched: dict | None = field(default=None, repr=False)
    postponed: str = ""   # why the cursor must stay: a letter still has attempts left
    seen: set[str] = field(default_factory=set)
    broken: bool = False   # the previous download broke off

    async def save_page(self, ids: list[str]) -> bool:
        """Commit each arrival promptly and pace full reads across page boundaries."""
        acc = self.account
        new, _ = await filter_new_ids(ids, MAX_PER_RUN - self.processed, acc.email)
        self.seen.update(new)
        for mid in new:
            if self.processed >= MAX_PER_RUN:
                return False
            letter = self.letters.get(mid)
            if letter and monotonic() < letter.retry_at:
                self.postponed = letter.reason
                continue
            await asyncio.sleep(max(0, self.next_full - monotonic()))
            if not await still_current(acc):
                return False
            self.next_full = monotonic() + gmail_api.FULL_INTERVAL
            try:
                saved = await self.save_letter(mid)
            except Exception as error:
                if not is_letter_fault(error):
                    raise
                # The database answers here, so the mailbox can go on without this letter.
                if not await still_current(acc):
                    return False
                await self.set_aside(mid, error)
                # The second broken download in a row is the network, not the letters.
                if isinstance(error, httpx.TransportError):
                    if self.broken:
                        raise
                    self.broken = True
                else:
                    self.broken = False
                continue
            finally:
                self.fetched = None  # release MIME parts before fetching another message
            if not saved:
                return False
            self.letters.pop(mid, None)
            self.broken = False
        return True

    async def save_letter(self, mid: str) -> bool:
        acc = self.account
        messages = await fetch_full_messages(self.token, [mid])
        self.fetched = messages[0] if messages else None
        specs = [_format_event(acc.email, m) for m in messages
                 if not {"SPAM", "TRASH", "DRAFT"}.intersection(m.get("labelIds", []))]
        if not specs:
            return True
        await self.add_attachments(messages[0], specs[0])
        if not await still_current(acc):
            return False
        await self.write(specs)
        return True

    async def write(self, specs: list[dict]) -> None:
        fresh = await insert_events(specs)
        self.processed += len(specs)
        self.inserted += len(fresh)
        await sync_author_entities(fresh, source="gmail",
                                   author_of=_correspondent_entity_of(self.account.email))

    async def set_aside(self, mid: str, error: Exception) -> None:
        """Another attempt later, or a stub event instead of the letter. See quarantine.py."""
        letter = self.letters.setdefault(mid, BadLetter())
        if not letter.failed(error):
            self.postponed = letter.reason
            log.warning("Gmail account %s: letter %s failed, attempt %d (%s)",
                        self.account.id, mid, letter.attempts, letter.reason)
            return
        try:
            await self.write([quarantine_event(self.account.email, mid, letter, self.fetched)])
        except Exception:  # noqa: BLE001 — its headers may be what the database refuses
            await self.write([quarantine_event(self.account.email, mid, letter, None)])
        del self.letters[mid]
        log.error("Gmail account %s: letter %s quarantined after %d attempts (%s)",
                  self.account.id, mid, letter.attempts, letter.reason)

    async def add_attachments(self, msg: dict, spec: dict) -> None:
        """Текст вложений в событие; сбой чтения вложений не мешает сохранить письмо.
        Только по явному режиму и для личных ящиков (`attachments.live_enabled`)."""
        if not live_enabled(self.account.email):
            return
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                blocks, names = await attachment_blocks(client, self.token, msg)
        except Exception as e:  # noqa: BLE001 — письмо важнее вложения
            log.warning("вложения письма %s пропущены: %s", msg.get("id"), e)
            return
        apply_blocks(spec, blocks, names)

    async def run(self, box: Mailbox) -> str | None:
        acc = self.account
        start = box.cursor or (acc.history_id if acc.last_polled_at else None)
        if start:
            try:
                async for ids, end in history_pages(self.token, start):
                    if not await self.save_page(ids):
                        return None
                    if end is not None:
                        # Include delayed search results after bootstrap and restarts.
                        if monotonic() >= box.reconcile_at:
                            if not await self.reconcile():
                                return None
                            self.after_listing(box, 6 * 3600)
                        return None if self.held() else end
            except HistoryExpired:
                box.cursor = ""
                log.info("Gmail history expired, reconciling account %s", acc.id)
        # Snapshot BEFORE scanning. Changes during pagination will be replayed.
        cursor = await snapshot_id(self.token)
        if not await self.reconcile():
            return None
        self.after_listing(box, 300)
        if self.held():
            box.cursor = cursor   # in memory only: a restart lists again from the stored cursor
            return None
        return cursor

    def held(self) -> bool:
        """A waiting letter keeps the cursor even when this run has not met it: only a full listing may find it."""
        if self.letters and not self.postponed:
            self.postponed = next(iter(self.letters.values())).reason
        return bool(self.postponed)

    def after_listing(self, box: Mailbox, pause: float) -> None:
        """The next full listing: when the first waiting letter is due, otherwise after `pause`."""
        for mid in self.letters.keys() - self.seen:
            del self.letters[mid]   # no longer in the mailbox
        due = min((letter.retry_at for letter in self.letters.values()), default=float("inf"))
        box.reconcile_at = min(due, monotonic() + pause)

    async def reconcile(self) -> bool:
        async for ids in list_pages(self.token, build_query(self.account.last_polled_at)):
            if not await self.save_page(ids):
                return False
        return True
