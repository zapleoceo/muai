"""Детерминированный предфильтр до классификации. Отсекает только два явных вида шума.

1. Наши собственные служебные сообщения: отправитель — свой бот. Иначе уведомление
   Офиса возвращается во входящие и становится новой задачей.
2. Явная массовая рассылка Gmail: List-Unsubscribe, List-Id, Precedence bulk/list
   или категории promotions/social/forums (ingestor кладёт их в metadata.bulk).

Не отсекаются целые каналы и «сервисные» отправители: подтверждения оплаты,
доставки, банковские уведомления и чеки остаются фактами.
"""
from __future__ import annotations

import os

from dashboard.console.inbox.policy import Row

DEFAULT_BOT = "Dimondra_Ai_Bot"


def _names() -> frozenset[str]:
    raw = [os.getenv("TELEGRAM_BOT_USERNAME", DEFAULT_BOT), DEFAULT_BOT,
           *os.getenv("OWN_BOT_USERNAMES", "").split(",")]
    return frozenset(x.strip().lstrip("@").casefold() for x in raw if x.strip())


def _ids() -> frozenset[str]:
    # Числовой id бота — префикс токена. Сам токен не читаем и не храним.
    raw = [os.getenv("TELEGRAM_BOT_TOKEN", "").split(":", 1)[0], *os.getenv("OWN_BOT_IDS", "").split(",")]
    return frozenset(x.strip() for x in raw if x.strip().isdecimal())


def own_notice(row: Row) -> bool:
    if row["source"] != "telegram":
        return False
    meta = row["meta"] or {}
    name = str(meta.get("sender_username") or "").strip().lstrip("@").casefold()
    return (bool(name) and name in _names()) or (
        meta.get("sender_id") is not None and str(meta["sender_id"]) in _ids())


def bulk_mail(row: Row) -> bool:
    return row["source"] == "gmail" and bool((row["meta"] or {}).get("bulk"))


def reason(row: Row) -> str | None:
    if own_notice(row):
        return "Собственное уведомление Офиса · не поручение"
    if bulk_mail(row):
        return "Массовая рассылка по заголовкам письма"
    return None
