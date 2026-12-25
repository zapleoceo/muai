"""Single-use continuations for one userbot's live Telegram iterators."""
from __future__ import annotations

import asyncio
import logging
import secrets
from builtins import aiter, anext
from collections.abc import AsyncIterator
from time import monotonic
from typing import Any

from telethon import TelegramClient, errors, functions, types, utils
from vera_shared.db.duet_grants import DuetGrant
from vera_shared.db.duet_usage import Denied

log = logging.getLogger(__name__)
_STEPS = 200
_SOFT_SECONDS = 6
_HARD_SECONDS = 10
_TTL = 180
_MAX_SCANS = 8
_MAX_KEYS = 10_000


class _Restart(Exception):
    pass


async def current_dialogs(client: TelegramClient, peers: list[Any]) -> set[int]:
    """Which of these chats are dialogs of the account now, without listing all of them."""
    request = functions.messages.GetPeerDialogsRequest([types.InputDialogPeer(p) for p in peers])
    try:
        current = await client(request)
    except errors.ChannelPrivateError:
        return set()
    live = {utils.get_peer_id(d.peer) for d in current.dialogs if d.top_message}
    # A channel can be asked about without being in it. A basic group the owner was removed from stays in the list.
    left = {utils.get_peer_id(c) for c in current.chats
            if isinstance(c, types.ChannelForbidden) or (isinstance(c, types.Channel) and c.left)}
    return live - left


class _Scan:
    def __init__(self, client: TelegramClient, binding: tuple[Any, ...], after: int | None) -> None:
        self.client = client
        self.binding = binding
        self.after = after
        self.until = monotonic() + _TTL
        # Telethon resets a RequestIter in __aiter__. Only call it once, even across pages.
        self.dialogs: AsyncIterator[Any] | None = aiter(client.iter_dialogs())
        self.messages: AsyncIterator[Any] | None = None
        self.own: dict[int, Any] = {}
        self.seen: set[tuple[int, int]] = set()
        self.pending: Any = None

    async def read(self, operation: str, query: str | None, chat_id: int | None,
                   limit: int, rows: list[Any], counts: list[int]) -> bool:
        """True only when the live iterator actually ended."""
        deadline = monotonic() + _SOFT_SECONDS
        if self.pending is not None:
            rows.append(self.pending)
            self.pending = None
        for _ in range(_STEPS):
            if monotonic() >= deadline:
                break
            if len(self.own) + len(self.seen) >= _MAX_KEYS:
                raise _Restart
            if self.dialogs is not None:
                dialog = await anext(self.dialogs, None)
                if dialog is None:
                    if self.after is not None:
                        raise _Restart
                    if operation == "chats":
                        return True
                    if chat_id is not None:
                        raise Denied(404, "dialog_not_found")
                    self.dialogs = None
                    continue
                counts[0] += 1
                if dialog.id in self.own:
                    raise _Restart
                self.own[dialog.id] = dialog.input_entity
                if operation == "search":
                    if dialog.id == chat_id:
                        self.dialogs = None
                elif self.after is not None:
                    if dialog.id == self.after:
                        self.after = None
                elif (query or "").casefold() in (dialog.name or "").casefold():
                    if len(rows) == limit:
                        self.pending = dialog
                        break
                    rows.append(dialog)
                continue
            if self.messages is None:
                peer = self.own[chat_id] if chat_id is not None else None
                self.messages = aiter(self.client.iter_messages(peer, search=query, limit=None))
            message = await anext(self.messages, None)
            if message is None:
                return True
            counts[1] += 1
            key = message.chat_id, message.id
            if (message.chat_id in self.own and key not in self.seen
                    and (chat_id is None or message.chat_id == chat_id)):
                self.seen.add(key)
                rows.append(message)
                if len(rows) == limit:
                    break
        return False

    async def verify(self, rows: list[Any], operation: str) -> None:
        # A public result or a cached input peer alone never establishes dialog membership.
        ids = {r.id if operation == "chats" else r.chat_id for r in rows}
        if not ids:
            return
        if not ids <= await current_dialogs(self.client, [self.own[i] for i in ids]):
            raise _Restart


def _meta(status: str, cursor: str | None = None) -> dict[str, Any]:
    return {"status": status, "partial": status != "exhausted", "next_cursor": cursor,
            "snapshot": False}


class DialogPages:
    """One cache per router and client. No bearer or cursor contents on disk."""

    def __init__(self, client: TelegramClient) -> None:
        self.client = client
        self._saved: dict[str, tuple[_Scan, asyncio.TimerHandle]] = {}

    def _take(self, cursor: str) -> _Scan | None:
        item = self._saved.pop(cursor, None)
        if item is None:
            return None
        scan, timer = item
        timer.cancel()
        return scan

    def _save(self, scan: _Scan) -> str:
        if len(self._saved) >= _MAX_SCANS:
            self._take(next(iter(self._saved)))
        cursor = secrets.token_hex(16)
        timer = asyncio.get_running_loop().call_later(scan.until - monotonic(), self._take, cursor)
        self._saved[cursor] = scan, timer
        return cursor

    async def page(self, owner: int, grant: DuetGrant, operation: str, query: str | None,
                   chat_id: int | None, limit: int, cursor: str | None,
                   after: int | None = None) -> tuple[list[Any], dict[str, Any]]:
        binding = owner, grant, operation, query, chat_id
        if cursor is not None and after is not None:
            raise Denied(422, "invalid_arguments")
        # Pop before the first await. Races, cancellation and failures cannot reuse a position.
        scan = self._take(cursor) if cursor else _Scan(self.client, binding, after)
        start = monotonic()
        if scan is None or scan.binding != binding or scan.until <= start:
            return [], _meta("restart")
        counts = [0, 0]
        rows: list[Any] = []
        try:
            async with asyncio.timeout(min(_HARD_SECONDS, scan.until - start)):
                ended = await scan.read(operation, query, chat_id, limit, rows, counts)
                await scan.verify(rows, operation)
        except (OSError, errors.RPCError, _Restart):
            return [], _meta("restart")
        finally:
            log.info("telegram_duet page dialogs=%d messages=%d elapsed_ms=%d",
                     *counts, (monotonic() - start) * 1000)
        if ended:
            return rows, _meta("exhausted")
        return rows, _meta("partial", self._save(scan))
