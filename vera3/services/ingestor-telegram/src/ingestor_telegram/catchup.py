"""Read what arrived while the userbot was not listening: a deploy, a crash, a broken connection.

Telegram delivers only new updates to a fresh connection, so after each one every dialog that
was active since the covered mark is read again and the unknown messages go through the same
`save_message` as live ones. The mark moves only after a complete pass, therefore an
interrupted pass starts over from the same place. Live messages are handled in parallel.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from vera_shared.telegram_accounts import TelegramSlot, telegram_account
from vera_shared.timeutil import utc_naive_now

from ingestor_telegram.catchup_lag import LaggingChats
from ingestor_telegram.catchup_read import (
    ChatsUnread,
    Save,
    read_missed,
    telegram_answers,
)
from ingestor_telegram.catchup_store import (
    last_saved_at,
    load_mark,
    save_mark,
)

log = logging.getLogger("tg")

#: Telethon may notice a silent gap only after 15 minutes without updates, so the last
#: minutes before the mark are not trusted. Clock skew with Telegram also fits in here.
OVERLAP = timedelta(minutes=20)
#: As deep as Gmail and Slack go after an outage. Older history: `python -m ingestor_telegram.backfill`.
MAX_AGE = timedelta(days=7)
MARK_S = 60.0
SWEEP_S = 1800.0
RETRY_FIRST_S = 5.0
RETRY_MAX_S = 900.0
DIALOG_ATTEMPTS = 3


def reading_floor(covered: datetime, now: datetime) -> datetime:
    """The moment to read from: a little before the mark, never deeper than MAX_AGE."""
    return max(covered - OVERLAP, now - MAX_AGE)


async def starting_floor(slot: TelegramSlot, now: datetime) -> datetime:
    """`now` is a moment before connecting: live messages after it say nothing about the gap.
    An account without a mark and without messages for MAX_AGE starts from `now`."""
    covered = await load_mark(slot.id)
    if covered is None:
        covered = await last_saved_at(telegram_account(slot.id), now - MAX_AGE, now) or now
        await save_mark(slot.id, covered)
    if now - covered > MAX_AGE:
        log.error("Telegram gap of %d h is deeper than the catch-up, the older part needs a backfill",
                  (now - covered).total_seconds() // 3600)
    return reading_floor(covered, now)


class Catchup:
    """One per connection, created before connecting. `save` must keep a message it cannot store; `hold` stops the mark
    while such a message exists only in memory."""

    def __init__(self, client: Any, slot: TelegramSlot, save: Save,
                 hold: Callable[[], bool] = lambda: False) -> None:
        self._client, self._slot, self._save, self._hold = client, slot, save, hold
        self._lagging = LaggingChats(slot.id)
        self._read_from = utc_naive_now()

    async def prepare(self) -> datetime:
        """The database is asked here, after connecting, so a slow answer delays only the catch-up."""
        pause = RETRY_FIRST_S
        while True:
            try:
                await self._lagging.load()
                return await starting_floor(self._slot, self._read_from)
            except Exception as exc:  # noqa: BLE001 — live messages go on, the start is asked again
                log.warning("Telegram catch-up not started (%s), again in %d s", type(exc).__name__, pause)
            await asyncio.sleep(pause)
            pause = min(pause * 2, RETRY_MAX_S)

    async def run(self) -> None:
        await self._pass(await self.prepare())
        while True:
            for _ in range(int(SWEEP_S // MARK_S)):
                await asyncio.sleep(MARK_S)
                # Not the current moment: a message lost since the last pass is not found yet.
                await self._mark(self._read_from)
            # From the start of the last complete pass, however long it and the pauses took.
            await self._pass(self._read_from - OVERLAP, sweep=True)
            await self._lagging_pass()

    async def _pass(self, floor: datetime, *, sweep: bool = False) -> None:
        """Repeat with a growing pause until every chat is read or lags, then move the mark."""
        pause, done, failures = RETRY_FIRST_S, set(), Counter()
        stored, started = 0, utc_naive_now()
        while True:
            try:
                stored += await read_missed(
                    self._client, self._slot.id, lambda chat: None if chat in self._lagging else floor,
                    floor, self._save, done)
                break
            except ChatsUnread as exc:
                failures.update(exc.reasons.keys())
                stuck = [chat for chat in exc.reasons if failures[chat] >= DIALOG_ATTEMPTS]
                try:
                    # Another chat can be read, so Telegram works and the fault is in these chats.
                    if stuck and (done or await telegram_answers(self._client, exc.reasons)):
                        for chat in stuck:
                            await self._lagging.add(chat, floor, exc.reasons[chat])
                except Exception as error:  # noqa: BLE001 — not recorded, so still not skipped
                    log.warning("Telegram lagging chat not recorded (%s)", type(error).__name__)
                wait = pause
            except Exception as exc:  # noqa: BLE001 — the mark stays, nothing is skipped
                wait = max(pause, getattr(exc, "seconds", 0) or 0)
                log.warning("Telegram catch-up interrupted (%s), again in %d s", type(exc).__name__, wait)
            await asyncio.sleep(wait)
            pause = min(pause * 2, RETRY_MAX_S)
        if stored or not sweep:
            log.info("Telegram catch-up (primary=%s, sweep=%s): %d dialogs read, %d missed messages stored",
                     self._slot.id == "primary", sweep, len(done), stored)
        self._read_from = started
        await self._mark(started)

    async def _lagging_pass(self) -> None:
        """One try for each lagging chat that is due, from its own mark."""
        due = self._lagging.due()
        if not due:
            return
        done: set[int] = set()
        try:
            try:
                await read_missed(self._client, self._slot.id, due.get, min(due.values()), self._save, done)
                done = set(due)   # a chat missing from the list has nothing new or is gone
            except ChatsUnread as exc:
                for chat, reason in exc.reasons.items():
                    await self._lagging.add(chat, due[chat], reason)
                done = set(due) - set(exc.reasons)
            for chat in done:
                await self._lagging.drop(chat)
        except Exception as exc:  # noqa: BLE001 — the records stay, the next sweep tries again
            log.warning("Telegram lagging chats not read (%s)", type(exc).__name__)

    async def _mark(self, at: datetime) -> None:
        if self._hold() or not self._client.is_connected():
            return
        try:
            await save_mark(self._slot.id, at)
        except Exception as exc:  # noqa: BLE001 — an older mark only means more to re-read
            log.warning("Telegram catch-up mark not saved (%s)", type(exc).__name__)
