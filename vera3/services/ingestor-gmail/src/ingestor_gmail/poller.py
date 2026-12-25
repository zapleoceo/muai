"""Gmail poller — раз в N сек тянет новые письма из каждого активного аккаунта.

Использует OAuth refresh_token (сохранены в gmail_accounts). Не требует
re-auth — Google продлевает access_token из refresh.

Транспорт — `gmail_api`, разбор письма — `message_parse`, SQL — `gmail_store`;
здесь курсор, дедуп по БД и сам прогон. Прежние имена (`refresh_access`,
`_format_event`, `correspondent_of`, …) реэкспортируются отсюда. В журнал
аккаунт попадает по id, не по адресу: адрес — персональные данные.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic

import httpx
from vera_shared.crypto import decrypt
from vera_shared.db.engine import init_engine
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest import insert_events, sync_author_entities
from vera_shared.timeutil import utc_naive_now

from ingestor_gmail import gmail_api
from ingestor_gmail.attachments import apply_blocks, attachment_blocks, live_enabled
from ingestor_gmail.gmail_api import (
    HistoryExpired,
    ScopeInsufficient,
    TokenRevoked,
    fetch_full_messages,
    fetch_message_ids,
    fetch_messages,
    history_pages,
    list_pages,
    refresh_access,
    snapshot_id,
)
from ingestor_gmail.gmail_store import (
    load_known_message_ids,
    load_pollable_accounts,
    mark_account_failed,
    mark_account_polled,
    still_current,
)
from ingestor_gmail.message_parse import (
    _correspondent_entity_of,
    _extract_text,
    _format_event,
    _html_to_text,
    correspondent_of,
)
from ingestor_gmail.quarantine import (
    BadLetter,
    fault_reason,
    is_letter_fault,
    quarantine_event,
)

__all__ = [
    "ScopeInsufficient",
    "TokenRevoked",
    "_extract_text",
    "_format_event",
    "_html_to_text",
    "correspondent_of",
    "fetch_full_messages",
    "fetch_message_ids",
    "fetch_messages",
    "httpx",
    "refresh_access",
]

log = logging.getLogger("gmail")

POLL_S = max(5, int(os.environ.get("GMAIL_POLL_S", "10")))
# Предохранитель на прогон (не лимит выборки — идём по всем страницам до него).
MAX_PER_RUN = max(1, int(os.environ.get("GMAIL_MAX_PER_RUN", "500")))
CURSOR_OVERLAP = timedelta(hours=int(os.environ.get("GMAIL_CURSOR_OVERLAP_H", "24")))

_NO_SCOPE_ERROR = ("Нет доступа к Gmail (403): при входе не выдан "
                   "scope чтения писем. Переподключи с полным доступом.")


async def filter_new_ids(all_ids: list[str], per_run: int, account: str | None = None) -> tuple[list[str], bool]:
    """Отсечь уже забранные id по БД. truncated=True — новых больше per_run,
    курсор last_polled_at в этот прогон двигать нельзя (хвост доберём потом)."""
    if not all_ids:
        return [], False
    known = await load_known_message_ids(all_ids, account)
    new_ids = [i for i in dict.fromkeys(all_ids) if i not in known]
    return new_ids, len(new_ids) > per_run


def build_query(last_polled_at: datetime | None) -> str:
    """Поисковый запрос листинга.

    `after:YYYY/MM/DD` — календарные сутки, и Gmail считает их не в UTC, в
    котором хранится last_polled_at: письмо, пришедшее между UTC-полуночью и
    полуночью по Gmail, после опроса в первые часы UTC-суток выпадало из
    `after:` навсегда. Unix-время в секундах точное; отступ в CURSOR_OVERLAP
    покрывает письма, проиндексированные с опозданием (дубли отсекает
    filter_new_ids по БД).
    """
    if last_polled_at is None:
        return "newer_than:7d"
    since = last_polled_at.replace(tzinfo=UTC) - CURSOR_OVERLAP
    return f"after:{int(since.timestamp())}"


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


def _retry_delay(error: Exception, failures: int) -> int:
    delay = min(900, POLL_S * 2 ** min(failures, 7))
    if isinstance(error, httpx.HTTPStatusError):
        retry = error.response.headers.get("Retry-After", "")
        if retry.isdecimal():
            delay = max(delay, int(retry))
    return delay


async def poll_account(acc: GmailAccountRow, box: Mailbox | None = None) -> int:
    """One read-only mailbox sync. Advance only after the last committed page."""
    if acc.is_active is False or acc.needs_reauth:
        return 0
    box = box or Mailbox()
    if box.credential != acc.refresh_token_enc:
        box.credential = acc.refresh_token_enc
        box.access = box.cursor = ""
        box.retry_at = box.failures = box.reconcile_at = 0
    if monotonic() < box.retry_at:
        return 0
    sync = Sync(acc, "", letters=box.letters)
    started = utc_naive_now()
    try:
        for attempt in range(2):
            sync.token = await _access_token(acc, box)
            sync.postponed = ""
            sync.seen.clear()
            try:
                cursor = await sync.run(box)
                break
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 401:
                    raise
                box.access = ""
                if attempt:
                    raise
        await mark_account_polled(acc, started, cursor=cursor)
        if cursor is not None:
            box.cursor = ""
        if sync.postponed:
            await mark_account_failed(acc, sync.postponed, needs_reauth=False)
        box.failures = 0
    except (TokenRevoked, ScopeInsufficient) as error:
        box.access = ""
        reason = _NO_SCOPE_ERROR if isinstance(error, ScopeInsufficient) else "OAuth access revoked"
        await mark_account_failed(acc, reason, needs_reauth=True)
    except Exception as error:
        # Never log request URLs, headers, provider bodies or SQL parameters.
        reason = fault_reason(error)
        box.failures += 1
        box.retry_at = monotonic() + _retry_delay(error, box.failures)
        log.warning("Gmail account %s, retry scheduled (%s)", acc.id, reason)
        await mark_account_failed(acc, reason, needs_reauth=False)
    return sync.inserted


async def schedule(boxes: dict[int, Mailbox]) -> None:
    """One job per mailbox. A slow mailbox never delays another one."""
    accounts = {acc.id: acc for acc in await load_pollable_accounts()}
    for key, box in list(boxes.items()):
        if box.task:
            if not box.task.done():
                continue
            if not box.task.cancelled() and box.task.exception():
                log.error("Cannot record Gmail status for account %s", key)
            box.task = None
        if key not in accounts:
            del boxes[key]
    for key, account in accounts.items():
        box = boxes.setdefault(key, Mailbox())
        if box.task is None:
            box.task = asyncio.create_task(poll_account(account, box))


async def start_hub_server():
    """Internal `/hub/{op}` for the MCP hub, on :8000 inside the Docker network only."""
    import uvicorn
    from fastapi import FastAPI

    from ingestor_gmail.hub_http import router
    from ingestor_gmail.mark_read import router as mark_read_router

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.include_router(router())
    app.include_router(mark_read_router())
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8000,
                                           log_level="warning", access_log=False))
    return asyncio.create_task(server.serve())


async def main_loop() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    await init_engine()
    boxes: dict[int, Mailbox] = {}
    _hub_task = await start_hub_server()
    log.info("Gmail history polling every %ss", POLL_S)
    while True:
        start = monotonic()
        try:
            await schedule(boxes)
        except Exception as error:
            log.error("Gmail scheduler: %s", type(error).__name__)
        await asyncio.sleep(max(1, POLL_S - (monotonic() - start)))


if __name__ == "__main__":
    asyncio.run(main_loop())
