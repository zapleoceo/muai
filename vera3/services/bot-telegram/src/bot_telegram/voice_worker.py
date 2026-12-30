"""Voice intake: help belongs to the existing Room executor; non-help uses memory.

Цикл голосовой очереди в процессе бота. Части по обязанностям:
`voice_step` — один шаг очереди (`process_one`), `voice_open` — открытие срочной задачи
и предварительный ответ (`open_and_notify`), `voice_failures` — сообщения о неудачах
(`notify_failed`), `voice_texts` — тексты владельцу.

Short honest endings («опоздало», «не смогла») go through `owner_notices`, one per command.
Uncertain sources remain on the existing owner-confirmation hold. No historic
command is replayed and no Room ACK/offer is treated as acceptance."""
from __future__ import annotations

import asyncio
import logging
import time

from vera_shared.telegram_send import Send
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_commands import revive_stale

from bot_telegram.help_worker import track_help
from bot_telegram.owner_notices import deliver_notices
from bot_telegram.voice_failures import notify_failed
from bot_telegram.voice_step import process_one

log = logging.getLogger(__name__)

POLL_S = 2.0
#: Зависшие ищем реже: порог зависания десять минут, минута к нему ничего не меняет.
REVIVE_EVERY_S = 60.0
NOTICE_EVERY_S = 10.0


async def run_forever(send: Send, owner_id: int) -> None:
    if owner_id == 0:
        # Fail-closed, как `_owner_only` в боте: без адресата поручения ждут
        # в очереди, а не уходят кому попало.
        log.error("voice-worker: OWNER_TELEGRAM_ID не задан — поручения не исполняю")
        return
    log.info("voice-worker: запущен")
    resolving: set[asyncio.Task[None]] = set()
    revive_at = 0.0
    notice_at = 0.0
    while True:
        try:
            if time.monotonic() >= revive_at:
                await revive_stale()
                revive_at = time.monotonic() + REVIVE_EVERY_S
            if time.monotonic() >= notice_at:
                await notify_failed(send)
                await track_help(send, utc_naive_now())
                await deliver_notices(send, utc_naive_now())
                notice_at = time.monotonic() + NOTICE_EVERY_S
            busy = await process_one(send, owner_id, resolving)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Сбой БД или Telegram не имеет права убить воркер: очередь встала бы молча.
            log.exception("voice-worker: цикл упал")
            busy = False
        if not busy:
            await asyncio.sleep(POLL_S)
