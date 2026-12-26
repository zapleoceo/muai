"""Отправка в Telegram: общий вид отправителя и разбор отказа."""
from __future__ import annotations

from collections.abc import Awaitable, Callable

#: `Send(html, plain)` → id отправленного сообщения. plain — запасной текст на
#: случай, если Telegram отклонит HTML (см. formatting.plain_fallback).
Send = Callable[[str, str], Awaitable[int]]

DEFINITE_FAILURES = frozenset({
    "TelegramBadRequest", "TelegramForbiddenError", "TelegramUnauthorized",
    "TelegramNotFound", "TelegramRetryAfter", "TelegramConflictError",
    "TelegramEntityTooLarge", "TelegramMigrateToChat",
})


def classify_send_error(exc: BaseException) -> str:
    """`error` — Telegram точно не доставил (безопасно повторить); иначе `unknown`.

    Таймаут после отправки запроса, 5xx, обрыв соединения — исход неизвестен:
    сообщение могло дойти, автоповтора нет.
    """
    names = {c.__name__ for c in type(exc).__mro__}
    if names & DEFINITE_FAILURES or isinstance(exc, ConnectionRefusedError):
        return "error"
    if isinstance(exc, RuntimeError) and "OWNER_TELEGRAM_ID not set" in str(exc):
        return "error"  # отказ до обращения к Telegram
    return "unknown"
