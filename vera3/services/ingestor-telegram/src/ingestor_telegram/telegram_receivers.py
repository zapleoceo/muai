"""Живые подключения Telegram: подключение, переподключение, пульс и остановка."""
from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from vera_shared.crypto import decrypt
from vera_shared.telegram_accounts import (
    telegram_active,
    telegram_pulse,
    telegram_slots,
)

from ingestor_telegram.catchup import Catchup
from ingestor_telegram.message_save import save_message
from ingestor_telegram.message_spool import MessageSpool
from ingestor_telegram.tools_http import build_app
from ingestor_telegram.userbot_session import API_HASH, API_ID, SPOOL_DIR

log = logging.getLogger("tg")


class TelegramReceivers:
    """Separate live connections. Only the configured primary serves existing actions."""

    def __init__(self):
        self.clients = {}
        self.tasks = {}
        self.offline = build_app(None, media_client=self.media)
        self.app = self.offline

    async def media(self, slot_id):
        pair = self.clients.get(slot_id)
        if not pair or not await telegram_active(pair[0]):
            raise HTTPException(410, "Telegram account disconnected")
        return pair[1]

    async def route(self, scope, receive, send):
        if scope["path"] not in {"/healthz", "/media/download", "/media/info"}:
            pair = self.clients.get("primary")
            if not pair or not await telegram_active(pair[0]):
                return await JSONResponse({"error": "primary offline"}, status_code=503)(scope, receive, send)
        return await self.app(scope, receive, send)

    async def _heartbeat(self, slot):
        while True:
            try:
                await telegram_pulse(slot, True)
            except Exception as exc:
                log.warning("Telegram heartbeat failed (%s)", type(exc).__name__)
            await asyncio.sleep(30)

    async def listen(self, slot):
        from ingestor_telegram.avatar_backfill import run_avatar_backfill

        client = TelegramClient(StringSession(decrypt(slot.encrypted)), API_ID, API_HASH)
        background = []
        me_id: int | None = None

        async def save(message) -> bool:
            return await save_message(client, message, slot, me_id)

        spool = MessageSpool(SPOOL_DIR / slot.id, client, save)
        catchup = Catchup(client, slot, spool.store, hold=lambda: spool.only_in_memory)

        @client.on(events.NewMessage(incoming=True, outgoing=True))
        async def on_new(event):
            await spool.store(event.message)

        try:
            async with asyncio.timeout(45):
                await client.connect()
                if not await client.is_user_authorized() or not await telegram_active(slot):
                    return
                me_id = (await client.get_me()).id
            self.clients[slot.id] = (slot, client)
            if slot.id == "primary":
                self.app = build_app(client, media_client=self.media)
                background.append(asyncio.create_task(run_avatar_backfill(client)))
            background += [asyncio.create_task(job) for job in (
                self._heartbeat(slot), spool.run(), catchup.run())]
            log.info("Telegram listener connected (primary=%s)", slot.id == "primary")
            await client.run_until_disconnected()
        finally:
            self.clients.pop(slot.id, None)
            if slot.id == "primary":
                self.app = self.offline
            for job in background:
                job.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            await client.disconnect()

    async def _worker(self, slot):
        while True:
            try:
                await self.listen(slot)
            except Exception as exc:
                log.warning("Telegram listener unavailable (%s)", type(exc).__name__)
            try:
                await telegram_pulse(slot, False)
            except Exception as exc:
                log.warning("Telegram status unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)

    async def reconcile(self, slots):
        active = {s.id: s for s in slots if s.active}
        for key, (revision, task) in list(self.tasks.items()):
            if key not in active or active[key].revision != revision or task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.tasks.pop(key)
        for key, slot in active.items():
            if key not in self.tasks:
                self.tasks[key] = (slot.revision, asyncio.create_task(self._worker(slot)))

    async def watch(self):
        try:
            while True:
                try:
                    await self.reconcile(await telegram_slots())
                except Exception as exc:
                    log.warning("Telegram refresh failed (%s)", type(exc).__name__)
                await asyncio.sleep(5)
        finally:
            await self.reconcile([])
