"""Messages the database did not accept, kept on disk until it does.

One encrypted file per message in the session volume. A live message lands here when the
database is restarting or its chat cannot be resolved yet; it is retried with a growing
pause until it is stored and survives a restart of the container.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time
from typing import Any

from telethon.extensions import BinaryReader
from vera_shared.crypto import decrypt, encrypt
from vera_shared.db.faults import Fault, fault_of

log = logging.getLogger("tg")

RETRY_FIRST_S = 5.0
RETRY_MAX_S = 900.0
#: Both limits must pass, and a database outage spends no attempt, however long it lasts.
GIVE_UP_AFTER_S = 3 * 86400.0
GIVE_UP_ATTEMPTS = 10
STUCK = "stuck"


def pack_message(message: Any) -> str:
    return encrypt(base64.b64encode(bytes(message)).decode())


def unpack_message(blob: str, client: Any) -> Any:
    """The same object the live handler had; its chat and sender resolve through the client."""
    message = BinaryReader(base64.b64decode(decrypt(blob))).tgread_object()
    message._finish_init(client, {}, None)
    return message


@dataclass
class _Waiting:
    path: Path
    message: Any = None
    on_disk: bool = True
    waits: int = 0
    attempts: int = 0   # without database outages
    due: float = 0.0


async def read_message(path: Path, client: Any) -> Any:
    """From the file. If it cannot be read, for example after an update of Telethon changed the
    format, Telegram is asked again: the file name holds the chat and the message."""
    try:
        return unpack_message(path.read_text("ascii"), client)
    except Exception as exc:  # noqa: BLE001 — whatever is wrong with the file, the message is in Telegram
        log.warning("Telegram message file cannot be read (%s), asking Telegram", type(exc).__name__)
    chat_id, msg_id = map(int, path.stem.rsplit("_", 1))
    message = await client.get_messages(chat_id, ids=msg_id)
    if message is None:
        raise LookupError("the message is no longer in Telegram")
    return message


class MessageSpool:
    def __init__(self, folder: Path, client: Any, save: Callable[[Any], Awaitable[bool]]) -> None:
        self._folder, self._client, self._save = folder, client, save
        self._wake = asyncio.Event()
        self._waiting = {path.name: _Waiting(path) for path in sorted(folder.glob("*.msg"))}
        if self._waiting:
            log.info("Telegram: %d unsaved messages found on disk", len(self._waiting))

    @property
    def only_in_memory(self) -> bool:
        return any(not item.on_disk for item in self._waiting.values())

    async def store(self, message: Any) -> bool:
        """Save now or keep for a retry. True when a new event was stored."""
        try:
            return bool(await self._save(message))
        except Exception as exc:  # noqa: BLE001 — whatever failed, the message stays
            self._keep(message)
            log.warning("Telegram message not saved (%s), kept for retry, waiting: %d",
                        type(exc).__name__, len(self._waiting))
            return False

    def _keep(self, message: Any) -> None:
        path = self._folder / f"{message.chat_id}_{message.id}.msg"
        item = _Waiting(path, message, due=monotonic() + RETRY_FIRST_S)
        try:
            self._folder.mkdir(parents=True, exist_ok=True)
            draft = path.with_suffix(".tmp")
            with draft.open("w", encoding="ascii") as file:
                file.write(pack_message(message))
                file.flush()
                os.fsync(file.fileno())
            draft.replace(path)
        except Exception as exc:  # noqa: BLE001 — still retried from memory
            item.on_disk = False
            log.error("Telegram message is kept in memory only (%s)", type(exc).__name__)
        self._waiting[path.name] = item
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            await self.retry_due()
            pause = None
            if self._waiting:
                pause = max(0.0, min(i.due for i in self._waiting.values()) - monotonic())
            try:
                async with asyncio.timeout(pause):
                    await self._wake.wait()
            except TimeoutError:
                continue

    def _give_up(self, name: str, item: _Waiting, error: Exception) -> None:
        """Set a hopeless file apart, never delete it. Moved back, it is retried after a restart."""
        if not item.on_disk or item.attempts < GIVE_UP_ATTEMPTS:
            return
        try:
            if time() - item.path.stat().st_mtime < GIVE_UP_AFTER_S:
                return
            (self._folder / STUCK).mkdir(exist_ok=True)
            item.path.replace(self._folder / STUCK / name)
        except OSError as exc:
            log.error("Telegram message cannot be set apart (%s)", type(exc).__name__)
            return
        del self._waiting[name]
        log.error("Telegram message %s given up after %d attempts (%s), file moved to %s",
                  name, item.attempts, type(error).__name__, STUCK)

    async def retry_due(self) -> None:
        now, saved = monotonic(), 0
        for name, item in [(n, i) for n, i in self._waiting.items() if i.due <= now]:
            try:
                message = item.message or await read_message(item.path, self._client)
                await self._save(message)
                if item.path.exists():  # a message kept in memory only may have no folder at all
                    item.path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001 — one message must not hold the others
                item.waits += 1
                outage = fault_of(exc) is Fault.OUTAGE
                item.attempts += not outage
                item.due = monotonic() + min(RETRY_MAX_S, RETRY_FIRST_S * 2 ** min(item.waits, 10))
                log.warning("Telegram message still not saved, attempt %d (%s)",
                            item.waits, type(exc).__name__)
                if not outage:
                    self._give_up(name, item, exc)
                continue
            if self._waiting.get(name) is item:
                del self._waiting[name]
            saved += 1
        if saved:
            log.info("Telegram: %d kept messages saved, %d waiting", saved, len(self._waiting))
            for item in self._waiting.values():  # the outage is over, do not wait out its pauses
                item.due = 0.0
