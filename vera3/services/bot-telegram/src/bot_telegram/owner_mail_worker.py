"""Отправка исходящих владельцу и общая пауза, о которой просит Telegram."""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import EditMessageText, SendMessage
from vera_shared.inbox import alarm
from vera_shared.owner_mail import box
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
PASS_S = 2
PER_PASS = 20
Send = Callable[..., Awaitable[int]]


class SharedPause(BaseRequestMiddleware):
    """После 429 ни один отправитель не обращается к Telegram до конца паузы: каждый получает точный отказ."""

    def __init__(self, clock: Callable[[], datetime] = utc_naive_now) -> None:
        self.clock, self.until = clock, clock()

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        left = (self.until - self.clock()).total_seconds()
        if isinstance(method, (SendMessage, EditMessageText)) and left > 0:
            raise TelegramRetryAfter(method=method, message="shared pause", retry_after=math.ceil(left))
        try:
            return await make_request(bot, method)
        except TelegramRetryAfter as exc:
            self.until = max(self.until, self.clock() + timedelta(seconds=exc.retry_after))
            raise


async def deliver_due(send: Send, now: datetime) -> int:
    """Отправить всё, чему пора. → сколько подтверждено. Отказ одному не держит остальные."""
    sent = 0
    for step in (box.settle_unclear, alarm.stop_settled):
        try:
            await step(now)
        except Exception as exc:  # the new mail, an alarm first of all, does not wait for the old one
            log.warning("owner mail recovery failed: %s", type(exc).__name__)
    for _ in range(PER_PASS):
        mail = await box.claim(now)
        if mail is None:
            break
        receipt, error = None, None
        try:
            options = {"reply_to": mail.reply_to} if mail.reply_to else {}
            if mail.edit_id:
                options["edit_id"] = mail.edit_id
            receipt = await send(mail.html, mail.plain, **options)
            sent += 1
        except Exception as exc:
            error = exc
            log.warning("owner mail %s: %s", mail.key, type(exc).__name__)
        await box.settle(mail.key, receipt, error, now)
    return sent


async def mail_loop(send: Send) -> None:
    try:
        await box.forget_old(utc_naive_now())
    except Exception as exc:
        log.warning("owner mail cleanup failed: %s", type(exc).__name__)
    while True:
        try:
            await deliver_due(send, utc_naive_now())
        except Exception as exc:
            log.warning("owner mail pass failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
