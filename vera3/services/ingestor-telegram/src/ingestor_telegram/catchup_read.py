"""One reading of the chats for the catch-up. When to read and what to do after a failure: catchup.py."""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatForbiddenError,
    ChatIdInvalidError,
    FloodPremiumWaitError,
    FloodWaitError,
    PeerIdInvalidError,
    UserBannedInChannelError,
)
from vera_shared.ingest_policy import is_ignored_chat

from ingestor_telegram.catchup_store import known_keys
from ingestor_telegram.message_parts import telegram_event_key

log = logging.getLogger("tg")

#: Messages per turn of one dialog. A busy group gives way to the others and continues later.
CHUNK = 200
PAUSE_S = 1.0
#: Dialogs come newest first, but a pinned or a drafted one can stand above its date.
STALE_STREAK = 20
SERVICE_CHAT = 777000
#: The owner is out of the chat or it no longer exists. Every other refusal may pass.
CLOSED = (ChannelInvalidError, ChannelPrivateError, ChatForbiddenError, ChatIdInvalidError,
          PeerIdInvalidError, UserBannedInChannelError)

Save = Callable[[Any], Awaitable[bool]]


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


class ChatsUnread(Exception):
    """Some chats failed for a reason that may pass."""

    def __init__(self, reasons: dict[int, str]) -> None:
        super().__init__(f"{len(reasons)} chats not read")
        self.reasons = reasons


async def _save_unknown(slot_id: str, chat_id: int, batch: list[Any], floor: datetime, save: Save) -> int:
    # The date is checked here too: history older than the floor must never be stored as new.
    # A live connection does not deliver service messages (joined, pinned) either.
    by_key = {telegram_event_key(slot_id, chat_id, m.id): m for m in batch
              if m.date.replace(tzinfo=None) >= floor and not getattr(m, "action", None)}
    known = await known_keys(list(by_key))
    return sum([bool(await save(message)) for key, message in by_key.items() if key not in known])


async def read_missed(client: Any, slot_id: str, floors: Callable[[int], datetime | None], floor: datetime,
                      save: Save, done: set[int], read_tops: dict[int, int] | None = None) -> int:
    """Read every chat active since `floor` and not in `done`; the number of stored messages.

    `floors` gives the moment to read a chat from, None to leave it alone. `read_tops` remembers
    the newest message of each chat at its last reading: without a newer one the chat is not
    opened. That this message is stored proves nothing, one before it may be missing.
    A closed chat is dropped. Any other failure of a chat lets the rest finish and is raised at
    the end. A broken connection is raised at once.
    """
    read_tops = {} if read_tops is None else read_tops
    dialogs = [d for d in await active_dialogs(client, floor) if d.id not in done
               and (start := floors(d.id)) and d.date.replace(tzinfo=None) >= start]
    tops = {d.id: d.message.id for d in dialogs if d.message}
    dialogs = [d for d in dialogs if d.id not in tops or read_tops.get(d.id) != tops[d.id]]
    queue = deque((dialog, 0) for dialog in dialogs)
    stored, failed = 0, {}
    while queue:
        dialog, after = queue.popleft()
        start = floors(dialog.id) or floor
        try:
            batch = await _read_chunk(client, dialog, start, after)
        except (FloodWaitError, FloodPremiumWaitError) as exc:
            log.warning("Telegram catch-up told to wait %d s", exc.seconds)
            queue.appendleft((dialog, after))
            await asyncio.sleep(exc.seconds + 1)
            continue
        except OSError:   # with ConnectionError and TimeoutError: nothing to do with this chat
            raise
        except CLOSED as exc:
            log.warning("Telegram catch-up: chat %s is closed (%s)", dialog.id, type(exc).__name__)
            done.add(dialog.id)
        except Exception as exc:  # noqa: BLE001 — unknown means temporary, the chat is not lost
            log.warning("Telegram catch-up: chat %s not read (%s)", dialog.id, type(exc).__name__)
            failed[dialog.id] = type(exc).__name__
        else:
            stored += await _save_unknown(slot_id, dialog.id, batch, start, save)
            if len(batch) >= CHUNK:
                queue.append((dialog, batch[-1].id))
            else:
                done.add(dialog.id)
                if dialog.id in tops:
                    read_tops[dialog.id] = tops[dialog.id]
        if queue:
            await asyncio.sleep(PAUSE_S)
    if failed:
        raise ChatsUnread(failed)
    return stored
