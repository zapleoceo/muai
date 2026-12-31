"""Owner approval of Claude Duet's Telegram sends: preview with Send / Cancel in Vera's bot.

The agent cannot approve itself: only a button press whose from.id is OWNER_TELEGRAM_ID,
on the very preview message, moves a pending send to approved — once. The bot then asks
the userbot to send it over a secret only these two services hold. A message to the owner
himself needs no approval: see own_messages.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime

import httpx
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_direct as direct
from vera_shared.db import duet_media
from vera_shared.db import duet_pending as pending
from vera_shared.db.duet_usage import Denied
from vera_shared.db.engine import get_session
from vera_shared.hub.telegram import family_agent
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic
from vera_shared.telegram_send import classify_send_error
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import shown_since, visible_text
from vera_shared.voice_help.send_policy import REPEAT_NOTE, retry_delay

from bot_telegram import own_messages, react_llm_notice
from bot_telegram.message_style import Field, Quote, card, clock, moment

log = logging.getLogger(__name__)
PREFIX = "td:"
_AUTHORS = {"dot": "DOT", duet.EDITOR: "Редактор BEER AI"}
# The bot has no inbound HTTP and the agent waits on the owner's phone, so a short poll
# of a tiny indexed table is the cheapest way to show a preview within seconds.
INTERVAL_S = 3.0
USERBOT = "http://ingestor-telegram:8000"
Execute = Callable[[str], Awaitable[str]]
# Refused previews: tries and the earliest next one. In memory: a preview lives ten minutes.
_refused: dict[str, tuple[int, datetime]] = {}


def enabled() -> bool:
    return bool(os.environ.get("DUET_APPROVAL_SECRET", ""))


def _fields(item: pending.Pending) -> list[Field]:
    reply = [("В ответ на сообщение", item.reply_to)] if item.reply_to else []
    return [("Кому", item.chat_title or item.chat_id), *reply]


def _author(item: pending.Pending) -> str:
    return _AUTHORS.get(family_agent(item.grant_family) or "", "Claude Duet")


def expired_html(item: pending.Pending) -> str:
    """The text itself stays in the preview above: it is stored encrypted and does not enter the common mail."""
    asked = [("Подготовлено", moment(item.created_at))] if item.created_at else []
    fields = [*_fields(item), ("Подготовил", _author(item)), *asked]
    if item.status == "unknown":
        return card("Не знаю, ушло ли сообщение от твоего имени", fields,
                    note="Отправка прервалась. Что сделать: проверь этот чат, прежде чем отправлять снова.")
    return card("Сообщение от твоего имени не отправлено: время подтверждения вышло", fields,
                note=f"Текст выше, в просьбе с кнопками. Действий не требуется; если оно нужно, попроси {_author(item)} "
                     "подготовить его снова.")


def preview_html(item: pending.Pending, *, repeat: bool = False) -> str:
    author = _author(item)
    return card(f"{author} просит отправить от твоего имени", _fields(item), [Quote(item.text or "")],
                note=f"{REPEAT_NOTE if repeat else ''}Кнопки действуют до {clock(item.expires_at)}.",
                purpose="approval")


def direct_notice_html(item: pending.Pending, *, repeat: bool = False) -> str:
    when = [("Когда", moment(item.created_at))] if item.created_at else []
    return card("Claude Duet отправил от твоего имени без подтверждения", [*_fields(item), *when],
                [Quote(item.text or "", "Начало текста")],
                note=f"{REPEAT_NOTE if repeat else ''}Закрыть прямую отправку: Disconnect коннектора в claude.ai.")


def buttons(pending_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Отправить", callback_data=f"{PREFIX}s:{pending_id}"),
        InlineKeyboardButton(text="Отмена", callback_data=f"{PREFIX}c:{pending_id}")]])


async def _strike(bot: Bot, owner_id: int, message_id: int) -> None:
    try:
        await bot.edit_message_reply_markup(chat_id=owner_id, message_id=message_id, reply_markup=None)
    except TelegramAPIError as exc:
        log.info("duet approval: buttons of preview %s stay: %s", message_id, type(exc).__name__)


async def _close(bot: Bot, owner_id: int, message_id: int, note: str) -> None:
    """The answer to the owner's press."""
    await _strike(bot, owner_id, message_id)
    try:
        await bot.send_message(owner_id, note, reply_to_message_id=message_id)
    except TelegramBadRequest:
        log.info("duet approval: preview %s already gone", message_id)


async def _show_direct(bot: Bot, owner_id: int, item: pending.Pending) -> None:
    """At most once: a notice is claimed before sending and never resent after it went out."""
    if not await direct.take_notice(item.id):
        return
    try:
        sent = await bot.send_message(owner_id, direct_notice_html(
            item, repeat=item.notice_message_id == pending.SHOWN_AGAIN))
    except (TelegramNetworkError, TelegramServerError):
        # No answer, or a 5xx: Telegram may have shown it, so a resend could double it.
        log.warning("duet direct notice %s: outcome unknown, not resent", item.id)
        await direct.notice_unknown(item.id)
        return
    except TelegramAPIError as exc:
        # A clear 4xx refusal (BadRequest, Forbidden, RetryAfter): nothing was shown, retry later.
        log.warning("duet direct notice %s waits: %s", item.id, type(exc).__name__)
        await direct.untake_notice(item.id)
        return
    except Exception:
        log.exception("duet direct notice %s: outcome unknown", item.id)
        await direct.notice_unknown(item.id)
        return
    try:
        await direct.shown(item.id, sent.message_id)
    except Exception:
        log.exception("duet direct notice %s shown but not recorded", item.id)


async def _show_original(bot: Bot, owner_id: int, item: pending.Pending) -> int | None:
    async with duet_media.materialize(item) as (path, meta):
        if not await pending.bot_file_ready(item):
            return None
        kind = "Фото" if meta["mode"] == "photo" else "Документ"
        label = (f"Оригинал для проверки перед отправкой. {kind} · {meta['bytes']} байт\n"
                 f"Получатель {item.chat_title or item.chat_id}\nSHA-256 {meta['sha256']}")
        original = await bot.send_document(owner_id, FSInputFile(path, filename=meta["filename"]),
                                           caption=label, parse_mode=None, disable_content_type_detection=True)
        return original.message_id


async def _show_preview(bot: Bot, owner_id: int, item: pending.Pending) -> None:
    """One message per preview; without a receipt one repeat with a note. A refusal waits, others go on."""
    not_before = _refused.get(item.id, (0, None))[1]
    if not_before is not None and utc_naive_now() < not_before or not await pending.take_preview(item):
        return
    try:
        reply = {}
        if item.attachment_id:
            if not pending.intact(item):
                await pending.settle(item.id, "rejected")
                return
            original_id = item.original_message_id
            if original_id is None:
                original_id = await _show_original(bot, owner_id, item)
                if original_id is None or not await pending.original_shown(item.id, original_id):
                    return
            if not await pending.bot_file_ready(item):
                return
            reply = {"reply_to_message_id": original_id, "allow_sending_without_reply": False}
        sent = await bot.send_message(owner_id, preview_html(item, repeat=item.notice_message_id is not None),
                                      reply_markup=buttons(item.id), **reply)
    except Denied:
        await pending.settle(item.id, "rejected")
        return
    except Exception as exc:
        if classify_send_error(exc) == "error":
            tries = _refused.get(item.id, (0, None))[0] + 1
            _refused[item.id] = (tries, utc_naive_now() + retry_delay(exc, tries))
            await pending.untake_preview(item)
        log.warning("duet approval: preview %s not confirmed (%s)", item.id, type(exc).__name__)
        return
    _refused.pop(item.id, None)
    await pending.announced(item.id, sent.message_id)


async def sync(bot: Bot, owner_id: int) -> None:
    if owner_id == 0:
        raise RuntimeError("OWNER_TELEGRAM_ID not set — refusing to send")
    steps = {"expired": _strike_expired, "previews": _show_previews, "direct notices": _show_directs,
             "messages to the owner": own_messages.deliver_queued}
    for name, step in steps.items():
        try:
            await step(bot, owner_id)
        except Exception:  # the other steps do not wait for this one
            log.exception("duet approval: %s failed", name)
    await react_llm_notice.announce()


async def _strike_expired(bot: Bot, owner_id: int) -> None:
    for item in await pending.expire_overdue():
        _refused.pop(item.id, None)
        if not item.notice_message_id or item.notice_message_id < 0:
            continue
        async with get_session() as db:
            await box.post(db, f"duet-expired:{item.id}", Topic.APPROVAL, expired_html(item), utc_naive_now())
        await _strike(bot, owner_id, item.notice_message_id)


async def _show_previews(bot: Bot, owner_id: int) -> None:
    for item in await pending.unannounced():
        await _show_preview(bot, owner_id, item)


async def _show_directs(bot: Bot, owner_id: int) -> None:
    now = utc_naive_now()
    for item in await pending.stuck(direct.SHOWING, now):
        await _recover_direct(item, now)
    for item in await direct.unshown():
        await _show_direct(bot, owner_id, item)


async def _recover_direct(item: pending.Pending, now: datetime) -> None:
    """The bot stopped before the receipt: look into the chat, then repeat once with a note."""
    if number := await shown_since(item.decided_at or now, visible_text(direct_notice_html(item))):
        await direct.shown(item.id, number)
    elif not await pending.requeue(item, direct.NOTICE):
        await direct.notice_unknown(item.id)


async def call_userbot(pending_id: str) -> str:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    if not secret:
        return ("Не отправлено: отправка от твоего имени на сервере не настроена. "
                "Что сделать: отправь сообщение сам из Telegram.")
    try:
        async with httpx.AsyncClient(base_url=USERBOT, timeout=40, trust_env=False) as client:
            response = await client.post("/duet/execute", json={"pending_id": pending_id},
                                         headers={"X-Duet-Approval": secret})
    except httpx.HTTPError:
        log.warning("duet approval: userbot unreachable for %s", pending_id)
        return "Результат неизвестен: проверь чат, прежде чем просить снова."
    if response.status_code == 200:
        return "Отправлено."
    # Past 503 (refused before the send) a server error may come after Telegram already took the message.
    if response.status_code >= 500 and response.status_code != 503:
        return "Результат неизвестен: проверь чат, прежде чем просить снова."
    return (f"Не отправлено: сервер отклонил отправку (код {response.status_code}). "
            "Что сделать: проверь чат; если сообщения там нет, попроси Claude Duet подготовить его снова.")


async def press(bot: Bot, owner_id: int, data: str, from_id: int | None,
                message_id: int | None, execute: Execute = call_userbot) -> str:
    """Toast for the pressed button; anything but the owner on the preview changes nothing."""
    if owner_id == 0 or from_id != owner_id or message_id is None:
        return ""
    kind, _, pending_id = data.removeprefix(PREFIX).partition(":")
    if kind not in ("s", "c") or not pending_id:
        return ""
    outcome = await pending.decide(pending_id, message_id, approve=kind == "s")
    if outcome == "stale":
        return "Уже решено или время вышло."
    if outcome == "revoked":
        note = "Не отправлено: доступ Claude Duet к Telegram отозван."
    elif outcome == "cancelled":
        note = "Отменено, ничего не отправлено."
    else:
        note = await execute(pending_id)
    await _close(bot, owner_id, message_id, note)
    return note


async def run_forever(bot: Bot, owner_id: int, interval_s: float = INTERVAL_S) -> None:
    while True:
        try:
            await sync(bot, owner_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("duet approval pass failed")
        await asyncio.sleep(interval_s)
