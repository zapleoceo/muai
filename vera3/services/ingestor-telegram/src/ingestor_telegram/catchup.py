"""Read what arrived while the userbot was not listening: a deploy, a crash, a broken connection.

Telegram delivers only new updates to a fresh connection, so after each one every dialog that
was active since the covered mark is read again and the unknown messages go through the same
`save_message` as live ones. The mark moves only after a complete pass, therefore an
interrupted pass starts over from the same place. Live messages are handled in parallel.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from telethon.errors import FloodWaitError, RPCError
from vera_shared.ingest_policy import is_ignored_chat
from vera_shared.telegram_accounts import TelegramSlot, telegram_account
from vera_shared.timeutil import utc_naive_now

from ingestor_telegram.catchup_store import (
    known_keys,
    last_saved_at,
    load_mark,
    save_mark,
)
from ingestor_telegram.message_parts import telegram_event_key

log = logging.getLogger("tg")

#: Telethon may notice a silent gap only after 15 minutes without updates, so the last
#: minutes before the mark are not trusted. Clock skew with Telegram also fits in here.
OVERLAP = timedelta(minutes=20)
#: As deep as Gmail and Slack go after an outage. Older history: `python -m ingestor_telegram.backfill`.
MAX_AGE = timedelta(days=7)
#: Messages per turn of one dialog. A busy group gives way to the others and continues later.
CHUNK = 200
PAUSE_S = 1.0
MARK_S = 60.0
SWEEP_S = 1800.0
RETRY_FIRST_S = 5.0
RETRY_MAX_S = 900.0
DIALOG_ATTEMPTS = 3
#: Dialogs come newest first, but a pinned or a drafted one can stand above its date.
STALE_STREAK = 20
SERVICE_CHAT = 777000

Save = Callable[[Any], Awaitable[bool]]


def reading_floor(covered: datetime, now: datetime) -> datetime:
    """The moment to read from: a little before the mark, never deeper than MAX_AGE."""
    return max(covered - OVERLAP, now - MAX_AGE)


async def starting_floor(slot: TelegramSlot) -> datetime:
    """Call before connecting: the first live message would move `last_saved_at` past the gap."""
    now = utc_naive_now()
    covered = await load_mark(slot.id)
    if covered is None:
        covered = min(await last_saved_at(telegram_account(slot.id)) or now, now)
        await save_mark(slot.id, covered)
    if now - covered > MAX_AGE:
        log.error("Telegram gap of %d h is deeper than the catch-up, the older part needs a backfill",
                  (now - covered).total_seconds() // 3600)
    return reading_floor(covered, now)


def _rank(dialog: Any) -> int:
    """People first, then groups, then channels."""
    return 0 if dialog.is_user else 1 if dialog.is_group else 2


async def active_dialogs(client: Any, floor: datetime) -> list[Any]:
    found, stale = [], 0
    async for dialog in client.iter_dialogs():
        if dialog.date and dialog.date.replace(tzinfo=None) >= floor:
            stale = 0
            if dialog.id != SERVICE_CHAT and not is_ignored_chat(
                    getattr(dialog.entity, "username", None), dialog.name or ""):
                found.append(dialog)
        elif not dialog.pinned:
            stale += 1
            if stale >= STALE_STREAK:
                break
    return sorted(found, key=_rank)


async def _read_chunk(client: Any, dialog: Any, floor: datetime, after: int) -> list[Any]:
    """Oldest first, so an interrupted dialog has no hole in the middle."""
    start = {"min_id": after} if after else {"offset_date": floor}
    return [m async for m in client.iter_messages(
        dialog.input_entity, limit=CHUNK, reverse=True, wait_time=PAUSE_S, **start)]


async def _without_stored_top(slot_id: str, dialogs: list[Any]) -> list[Any]:
    tops = {d.id: telegram_event_key(slot_id, d.id, d.message.id) for d in dialogs if d.message}
    known = await known_keys(list(tops.values()))
    return [d for d in dialogs if tops.get(d.id) not in known]


async def read_missed(client: Any, slot_id: str, floor: datetime, save: Save,
                      *, sweep: bool = False) -> tuple[int, int]:
    """(dialogs read, messages stored). A sweep opens only dialogs whose newest message is unknown."""
    dialogs = await active_dialogs(client, floor)
    if sweep:
        dialogs = await _without_stored_top(slot_id, dialogs)
    queue = deque((dialog, 0, 0) for dialog in dialogs)
    stored = 0
    while queue:
        dialog, after, failures = queue.popleft()
        try:
            batch = await _read_chunk(client, dialog, floor, after)
        except FloodWaitError as exc:
            log.warning("Telegram catch-up told to wait %d s", exc.seconds)
            queue.appendleft((dialog, after, failures))
            await asyncio.sleep(exc.seconds + 1)
            continue
        except (RPCError, ValueError) as exc:
            failures += 1
            log.warning("Telegram catch-up: chat %s not read, attempt %d of %d (%s)",
                        dialog.id, failures, DIALOG_ATTEMPTS, type(exc).__name__)
            if failures < DIALOG_ATTEMPTS:
                queue.append((dialog, after, failures))
            await asyncio.sleep(PAUSE_S)
            continue
        by_key = {telegram_event_key(slot_id, dialog.id, m.id): m for m in batch}
        known = await known_keys(list(by_key))
        for key, message in by_key.items():
            if key not in known:
                stored += bool(await save(message))
        if len(batch) >= CHUNK:
            queue.append((dialog, batch[-1].id, 0))
        if queue:
            await asyncio.sleep(PAUSE_S)
    return len(dialogs), stored


class Catchup:
    """One per connection. `save` must keep a message it cannot store; `hold` stops the mark
    while such a message exists only in memory."""

    def __init__(self, client: Any, slot: TelegramSlot, save: Save,
                 hold: Callable[[], bool] = lambda: False) -> None:
        self._client, self._slot, self._save, self._hold = client, slot, save, hold
        self._floor: datetime | None = None

    async def prepare(self) -> None:
        self._floor = await starting_floor(self._slot)

    async def run(self) -> None:
        await self._pass(self._floor or utc_naive_now() - OVERLAP)
        while True:
            for _ in range(int(SWEEP_S // MARK_S)):
                await asyncio.sleep(MARK_S)
                await self._mark(utc_naive_now())
            since = utc_naive_now() - timedelta(seconds=SWEEP_S)
            await self._pass(since - OVERLAP, sweep=True)

    async def _pass(self, floor: datetime, *, sweep: bool = False) -> None:
        """Repeat with a growing pause until the whole pass succeeds, then move the mark."""
        pause = RETRY_FIRST_S
        while True:
            started = utc_naive_now()
            try:
                dialogs, stored = await read_missed(
                    self._client, self._slot.id, floor, self._save, sweep=sweep)
            except Exception as exc:  # noqa: BLE001 — the mark stays, nothing is skipped
                wait = max(pause, getattr(exc, "seconds", 0) or 0)
                log.warning("Telegram catch-up interrupted (%s), again in %d s", type(exc).__name__, wait)
                await asyncio.sleep(wait)
                pause = min(pause * 2, RETRY_MAX_S)
                continue
            if stored or not sweep:
                log.info("Telegram catch-up (primary=%s, sweep=%s): %d dialogs read, %d missed messages stored",
                         self._slot.id == "primary", sweep, dialogs, stored)
            await self._mark(started)
            return

    async def _mark(self, at: datetime) -> None:
        if self._hold() or not self._client.is_connected():
            return
        try:
            await save_mark(self._slot.id, at)
        except Exception as exc:  # noqa: BLE001 — an older mark only means more to re-read
            log.warning("Telegram catch-up mark not saved (%s)", type(exc).__name__)
