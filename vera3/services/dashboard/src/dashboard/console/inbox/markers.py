"""Подсказки агенту-диспетчеру: новый текст без цитаты, номера и суммы, кто отправитель.

Здесь ничего не решается. Всё найденное уходит агенту как контекст, решение принимает он.
"""
from __future__ import annotations

import re
from decimal import Decimal

from vera_shared.ingest.envelope import message_body
from vera_shared.telegram_react.settings import vera_bot

from dashboard.console.inbox.policy import Row

_INVOICE = re.compile(r"(?:сч[её]т[ау]?|заказ[ау]?|invoice|order)\s*(?:№|#|n[o.]?)?\s*"
                      r"([a-zа-я0-9-]*\d[a-zа-я0-9-]*)\b", re.I)
_AMOUNT = re.compile(r"(?<![\d,.])(\d+(?:[  ]\d{3})*(?:[,.]\d{1,2})?)\s*"
                     r"(₽|руб(?:ля|лей)?|rub|usd|\$|vnd|₫|eur|€|грн|uah|₴)(?!\w)", re.I)
_UNITS = {"₽": "rub", "руб": "rub", "рубля": "rub", "рублей": "rub", "$": "usd",
          "₫": "vnd", "€": "eur", "грн": "uah", "₴": "uah"}
_RMA = re.compile(r"\brma\s*(?:№|#|n[o.]?)?\s*[:\-]?\s*([a-z0-9-]*\d[a-z0-9-]*)\b", re.I)
_QUOTE_HEAD = re.compile(r"^(?:on\s.{0,300}?wrote:|.{0,200}?(?:пишет|написал\(а\)|написал|wrote):"
                         r"|-{2,}\s*(?:original message|пересланное сообщение|forwarded message).*)\s*$",
                         re.I | re.M)
_CARD = re.compile(r"#task:(?:[\w-]+:)?([\w.-]+)")


def invoice_refs(body: str) -> list[str]:
    """Номера счетов и заказов из текста (текст уже приведён к нижнему регистру)."""
    return _INVOICE.findall(body)


def paid_amount(body: str) -> tuple[Decimal, str] | None:
    """Единственная сумма с валютой в тексте, иначе None."""
    pairs = _AMOUNT.findall(body)
    if len(pairs) != 1:
        return None
    number, unit = pairs[0]
    return Decimal("".join(number.split()).replace(",", ".")), _UNITS.get(unit, unit)


def split_quote(body: str) -> tuple[str, bool]:
    """Новый текст письма и признак цитаты: строки «> …» и всё после «On … wrote:» или «… пишет:»."""
    cut = _QUOTE_HEAD.search(body)
    head = body[:cut.start()] if cut else body
    lines = head.splitlines()
    fresh = [x for x in lines if not x.lstrip().startswith(">")]
    return "\n".join(fresh).strip(), bool(cut) or len(fresh) != len(lines)


def refs(text: str) -> list[str]:
    """Номера счетов, заказов, RMA и сумма с валютой из нового текста."""
    text = text.casefold()
    found = [*invoice_refs(text), *("rma " + x for x in _RMA.findall(text))]
    if amount := paid_amount(text):
        found.append(f"{amount[0]} {amount[1]}")
    return list(dict.fromkeys(found))[:6]


def own_bot(row: Row) -> bool:
    return row["source"] == "telegram" and vera_bot(row["meta"] or {})


_VOICE = {"voice": "запись обсуждения со слушателя: это контекст, а не личное поручение Дмитрия",
          "voice_command": "голосовое поручение Дмитрия через Веру, подтверждено кодовой фразой"}


def sender_note(row: Row) -> str | None:
    """Кто или что породило сообщение: наш бот, запись слушателя, подтверждённая голосовая команда."""
    if row["source"] in _VOICE:
        return _VOICE[row["source"]]
    if not own_bot(row):
        return None
    card = _CARD.search(message_body(row.get("content")))
    if card:
        return f"отправитель — наш бот; похоже на уведомление Офиса о карточке {card.group(1)}"
    return "отправитель — наш бот"
