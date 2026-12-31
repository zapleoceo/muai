"""Telegram bot — Дима пишет, Вера 3.0 отвечает через search service."""
from __future__ import annotations

import asyncio
import logging
import os
from functools import partial
from typing import Any

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    LinkPreviewOptions,
    Message,
    ReplyParameters,
)
from vera_shared.office.chat_answer import question as needs_verification
from vera_shared.office.dispatch import live as office_dispatch
from vera_shared.office.dispatch.mode import dispatch_mode
from vera_shared.office.dispatch.wiring import pick_router
from vera_shared.room import stall_board
from vera_shared.telegram_react import settings as react_settings

from bot_telegram import (
    architecture_approval,
    chat_answer,
    dispatcher,
    duet_approval,
    office_alarms,
    office_closures,
    office_notice_worker,
    office_questions,
    office_waiting,
    owner_mail_worker,
    react_loop,
    stall_worker,
    voice_worker,
)
from bot_telegram.brain import BrainError, ask_brain, save_event
from bot_telegram.formatting import format_error, format_reply, plain_fallback

log = logging.getLogger(__name__)

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER_ID = int(os.environ.get("OWNER_TELEGRAM_ID", "0"))

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
bot.session.middleware(owner_mail_worker.SharedPause())
dp = Dispatcher()

#: Кнопки «Да / Нет» прежней версии (`vh:y:<id>`). Подтверждения больше нет,
#: но старые сообщения с кнопками остались в чате владельца. Обработчик нужен,
#: а не мёртв: без ответа на callback Telegram крутит индикатор загрузки на
#: кнопке бесконечно. Он только поясняет и снимает старые кнопки.
CALLBACK_PREFIX = "vh:"
STALE_BUTTON_TEXT = "Кнопки больше не нужны: задача уже открыта в комнате."


def _owner_only(message: Message) -> bool:
    # Fail-closed: без OWNER_TELEGRAM_ID бот молчит для всех, а не отвечает всем
    if OWNER_ID == 0:
        log.error("OWNER_TELEGRAM_ID not set — ignoring message from %s",
                  message.from_user.id if message.from_user else "?")
        return False
    return message.from_user is not None and message.from_user.id == OWNER_ID


@dp.message(Command("start", "help"))
async def cmd_start(message: Message):
    if not _owner_only(message):
        return
    await message.reply(
        "Привет. Я Вера 3.0 — твоя цифровая память.\n\n"
        "Просто напиши вопрос — я найду ответ в твоей истории "
        "(письма, чаты, события за всё время что я записываю).\n\n"
        "Команды:\n"
        "/stats — статистика мозга\n"
        "/help — это сообщение"
    )


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not _owner_only(message):
        return
    from sqlalchemy import func, select, text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    async with get_session() as s:
        total_events = (await s.execute(select(func.count(EventRow.id)))).scalar() or 0
        triaged = (await s.execute(
            select(func.count(EventRow.id)).where(EventRow.triage_status == "done")
        )).scalar() or 0
        # Эмбеддинги вынесены в event_embeddings (миграция 011)
        with_emb = (await s.execute(
            text("SELECT COUNT(*) FROM event_embeddings"))).scalar() or 0

    pct_triaged = 100 * triaged // max(total_events, 1)
    pct_emb = 100 * with_emb // max(total_events, 1)
    await message.reply(
        f"<b>Vera 3.0 stats</b>\n"
        f"События: <b>{total_events}</b>\n"
        f"Триаж: <b>{triaged}</b> ({pct_triaged}%)\n"
        f"Embeddings: <b>{with_emb}</b> ({pct_emb}%)\n"
        f"LLM: через брокер (aib.zapleo.com)"
    )


@dp.message(F.text)
async def on_message(message: Message):
    if not _owner_only(message):
        return
    query = message.text or ""
    if not query.strip():
        return

    if message.reply_to_message and (await office_alarms.handle_reply(message, OWNER_ID, bot.id)
                                     or await office_questions.handle_reply(message, OWNER_ID, bot.id)):
        return

    chat_id = message.chat.id
    user_id = message.from_user.id

    # Сохраняем вопрос Димы как событие (попадёт в триаж/embed/search)
    private = message.chat.type == "private" and chat_id == OWNER_ID
    if private and message.forward_origin is None and needs_verification(query):
        await chat_answer.begin(message, query)
        return
    original = message.reply_to_message
    await save_event(chat_id, message.message_id, "user", query,
                     sender_id=user_id, occurred_at=message.date, private=private,
                     forwarded=message.forward_origin is not None,
                     reply_to_msg_id=original.message_id if original and original.chat.id == chat_id else None)

    placeholder = await message.reply("🤔 Думаю…")

    try:
        try:
            answer = await ask_brain(query, chat_id, user_id)
        except BrainError as e:
            await placeholder.edit_text(f"⚠ Ошибка поиска: {e}")
            return
        raw_answer, provider = answer.raw, answer.provider
        reply_text = format_reply(raw_answer, provider, answer.cost_usd,
                                  answer.n_results, answer.n_history)
        try:
            sent = await placeholder.edit_text(reply_text)
        except TelegramBadRequest as e:
            # Экранирование в format_reply должно исключать это, но это
            # второй рубеж: если Telegram всё равно отклонил HTML (edge
            # case юникода/лимитов) — шлём без всякого форматирования,
            # чтобы Дима гарантированно получил ответ, а не тишину.
            log.warning("HTML reply rejected by Telegram (%s) — plain fallback", e)
            text, options = plain_fallback(reply_text)
            sent = await placeholder.edit_text(text, parse_mode=None, **options)

        # Сохраняем ответ Веры тоже как событие (сырой текст, без escape)
        reply_msg_id = sent.message_id if hasattr(sent, "message_id") else placeholder.message_id
        await save_event(chat_id, reply_msg_id, "vera", raw_answer,
                         private=private, reply_to_msg_id=message.message_id)
    except Exception as e:
        log.exception("Reply failed: %s", e)
        try:
            await placeholder.edit_text(format_error(e), parse_mode=None)
        except Exception:
            log.exception("Failed to deliver error message to Telegram")


async def send_to_owner(html: str, plain: str, *, question: bool = False, preview: bool = True,
                        reply_to: int | None = None, edit_id: int | None = None) -> int:
    """Единственный путь, которым бот пишет первым, — и только владельцу."""
    if OWNER_ID == 0:
        raise RuntimeError("OWNER_TELEGRAM_ID not set — refusing to send")
    if edit_id and reply_to:
        return await chat_answer.verified(bot, OWNER_ID, edit_id, reply_to, html, plain)
    options: dict[str, Any] = {}
    if reply_to:
        options["reply_parameters"] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
    if question or not preview:
        options["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
    if question:
        options["reply_markup"] = ForceReply(input_field_placeholder="Ответ исполнителю Офиса")
    try:
        sent = await bot.send_message(OWNER_ID, html, **options)
    except TelegramBadRequest as e:
        log.warning("HTML message rejected by Telegram (%s) — plain fallback", type(e).__name__)
        text, links = plain_fallback(html)
        sent = await bot.send_message(OWNER_ID, text if links else plain, parse_mode=None, **options, **links)
    return sent.message_id


@dp.callback_query(F.data.startswith(CALLBACK_PREFIX))
async def on_help_confirmation(callback: CallbackQuery):
    # Ничего не меняет ни для кого; владельцу — пояснение, чужому — пустой ответ.
    if OWNER_ID == 0 or callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer()
        return
    await callback.answer(STALE_BUTTON_TEXT)
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            log.info("help-callback: кнопки уже сняты")


@dp.callback_query(F.data.startswith(stall_board.PREFIX))
async def on_stall_board(callback: CallbackQuery):
    """Кнопки пульта зависших задач; чужое нажатие — пустой ответ без действия."""
    if OWNER_ID == 0 or callback.from_user is None or callback.from_user.id != OWNER_ID:
        await callback.answer()
        return
    try:
        toast = await stall_worker.press(bot, OWNER_ID, callback.data or "")
    except Exception:
        log.exception("stall board button failed")
        toast = "Не получилось, попробуйте ещё раз"
    await callback.answer(toast)


@dp.callback_query(F.data.startswith(architecture_approval.PREFIX))
async def on_architecture_approval(callback: CallbackQuery) -> None:
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != "private" or not callback.from_user:
        await callback.answer()
        return
    toast = await architecture_approval.press(OWNER_ID, callback.from_user.id, message.chat.id,
                                              message.message_id, callback.data or "")
    await callback.answer(toast)


@dp.callback_query(F.data.startswith(duet_approval.PREFIX))
async def on_duet_approval(callback: CallbackQuery):
    message_id = callback.message.message_id if isinstance(callback.message, Message) else None
    toast = await duet_approval.press(bot, OWNER_ID, callback.data or "",
                                      callback.from_user.id if callback.from_user else None,
                                      message_id)
    await callback.answer(toast)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("Vera 3.0 bot starting, owner=%s", OWNER_ID)
    office_mode = dispatch_mode()  # преждевременный OFFICE_DISPATCH=new — отказ старта
    from vera_shared.db.engine import init_engine
    await init_engine()
    worker = asyncio.create_task(voice_worker.run_forever(send_to_owner, OWNER_ID),
                                 name="voice-worker")
    dispatch_worker = asyncio.create_task(dispatcher.run_forever(OWNER_ID),
                                          name="office-dispatcher")
    workers = [worker, dispatch_worker]
    if OWNER_ID:
        workers.append(asyncio.create_task(architecture_approval.run_forever(bot, OWNER_ID),
                                           name="studio-review"))
        sender = partial(send_to_owner, question=True)
        workers.append(asyncio.create_task(office_questions.run_forever(sender, OWNER_ID, bot.id),
                                           name="office-questions"))
        workers.append(asyncio.create_task(owner_mail_worker.mail_loop(partial(send_to_owner, preview=False)),
                                           name="owner-mail"))
        workers.append(asyncio.create_task(office_waiting.waiting_loop(),
                                           name="office-waiting-cards"))
        workers.append(asyncio.create_task(office_alarms.alarm_loop(), name="office-alarms"))
        since = office_notice_worker.notice_cutover()
        workers.append(asyncio.create_task(office_closures.closures_loop(since), name="office-closures"))
    if OWNER_ID and since is not None:
        workers.append(asyncio.create_task(office_notice_worker.notice_loop(send_to_owner, since),
                                           name="office-closure-notices"))
    if office_mode == "shadow":
        workers.append(asyncio.create_task(office_dispatch.run_forever(pick_router()),
                                           name="office-dispatch-shadow"))
        from vera_shared.office.auto_release import loop as auto_release

        from bot_telegram import office_broker

        workers.append(asyncio.create_task(auto_release.run_forever(), name="office-auto-release"))

        if office_broker.configured():
            workers.append(asyncio.create_task(office_broker.run_forever(), name="office-broker"))
    if duet_approval.enabled():
        workers.append(asyncio.create_task(duet_approval.run_forever(bot, OWNER_ID),
                                           name="duet-approval"))
    if react_settings.enabled():
        workers.append(asyncio.create_task(react_loop.run_forever(OWNER_ID),
                                           name="telegram-react"))
    try:
        await dp.start_polling(bot)
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
