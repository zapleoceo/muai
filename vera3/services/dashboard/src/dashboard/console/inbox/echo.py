"""Собственное отправленное сообщение: наш бот сам написал владельцу, и оно вернулось входящим.

Здесь ничего не решается по тексту. Совпадение только по журналу доставки: аккаунт получателя, личный
чат с ботом, бот и номер сообщения. Любое сомнение оставляет входящее в обычном разборе.
"""
from __future__ import annotations

from vera_shared.room.office_notice import notice_origin

from dashboard.console.inbox.policy import Row

_FORWARD = ("forwarded", "forward", "fwd_from", "forward_from", "forwarded_from", "is_forward")


def _id(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


async def own_echo(row: Row) -> str | None:
    """«echo» — это наш отправленный отчёт, «wait» — отправка идёт, квитанции ещё нет, None — не наше."""
    meta = row["meta"] or {}
    if row["source"] != "telegram" or any(meta.get(k) for k in _FORWARD):
        return None
    bot, account = _id(meta.get("sender_id")), _id(meta.get("account_id"))
    # В личном чате с ботом номер диалога совпадает с номером бота.
    if bot is None or account is None or meta.get("chat_id") != bot:
        return None
    return await notice_origin(account_id=account, bot_id=bot, message_id=_id(meta.get("msg_id")), at=row["at"])
