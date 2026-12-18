"""Детерминированный предфильтр до классификации. Отсекает только два явных вида шума.

1. Наше собственное сообщение о закрытии карточки: отправитель — свой бот и текст имеет
   форму отчёта Офиса (✅ в начале и ссылка на карточку). Иначе отчёт возвращается во
   входящие и становится новой задачей. Прочие сообщения бота (ответы, сигналы монитора)
   проходят дальше.
2. Явная массовая рассылка Gmail: List-Unsubscribe, List-Id, Precedence bulk/list
   или категории promotions/social/forums (ingestor кладёт их в metadata.bulk).
   Рассылка не отсекается, если это чек, платёж, доставка или служебное подтверждение
   (`markers.service_notice`): такое письмо сверяется с открытой карточкой в `service.reconcile`.

Не отсекаются целые каналы и «сервисные» отправители: подтверждения оплаты,
доставки, банковские уведомления и чеки остаются фактами.
"""
from __future__ import annotations

import os
import re

from vera_shared.ingest.envelope import message_body

from dashboard.console.inbox import markers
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


_LEAD = re.compile(r"^(?:\[[^\]\n]{0,40}\]\s*)?✅")
_CARD_LINK = re.compile(r"/#task:|Як перевірити:|Подробности в карточке")


def own_bot(row: Row) -> bool:
    if row["source"] != "telegram":
        return False
    meta = row["meta"] or {}
    name = str(meta.get("sender_username") or "").strip().lstrip("@").casefold()
    return (bool(name) and name in _names()) or (
        meta.get("sender_id") is not None and str(meta["sender_id"]) in _ids())


def own_notice(row: Row) -> bool:
    """Только отчёт о закрытии карточки от нашего бота, а не любое его сообщение."""
    if not own_bot(row):
        return False
    body = message_body(row.get("content")).lstrip()
    return bool(_LEAD.match(body) and _CARD_LINK.search(body))


def bulk_mail(row: Row) -> bool:
    return row["source"] == "gmail" and bool((row["meta"] or {}).get("bulk"))


def service_held(row: Row) -> bool:
    """Рассылочные заголовки не отменяют чек, платёж или доставку: их сверяют с карточкой."""
    return bulk_mail(row) and markers.service_notice(row)


def reason(row: Row) -> str | None:
    if own_notice(row):
        return "Собственный отчёт Офиса о закрытии · не поручение"
    if bulk_mail(row) and not markers.service_notice(row):
        return "Массовая рассылка по заголовкам письма"
    return None
