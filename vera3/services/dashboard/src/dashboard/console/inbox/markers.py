"""Проверяемые опоры в тексте: номера заказов и счетов, суммы, признак служебного сообщения."""
from __future__ import annotations

import re
from decimal import Decimal

from vera_shared.ingest.envelope import message_body

from dashboard.console.inbox.policy import Row

_INVOICE = re.compile(r"(?:сч[её]т[ау]?|заказ[ау]?|invoice|order)\s*(?:№|#|n[o.]?)?\s*"
                      r"([a-zа-я0-9-]*\d[a-zа-я0-9-]*)\b", re.I)
_AMOUNT = re.compile(r"(?<![\d,.])(\d+(?:[ \u00a0]\d{3})*(?:[,.]\d{1,2})?)\s*"
                     r"(₽|руб(?:ля|лей)?|rub|usd|\$|vnd|₫|eur|€|грн|uah|₴)(?!\w)", re.I)
_UNITS = {"₽": "rub", "руб": "rub", "рубля": "rub", "рублей": "rub", "$": "usd",
          "₫": "vnd", "€": "eur", "грн": "uah", "₴": "uah"}
_SERVICE = re.compile(
    r"чек|квитанц|оплат|плат[её]ж|сч[её]т|заказ|доставк|посылк|отправлен|трек[- ]?номер|"
    r"receipt|invoice|payment|order|shipped|shipment|delivery|tracking|confirmation|подтвержд", re.I)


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


def text_of(row: Row) -> str:
    """Тема и текст письма в нижнем регистре, без шапки ингестора."""
    return f"{(row['meta'] or {}).get('subject') or ''}\n{message_body(row.get('content'))}".casefold()


def references(row: Row) -> frozenset[str]:
    return frozenset(invoice_refs(text_of(row)))


def service_notice(row: Row) -> bool:
    """Чек, платёж, доставка, подтверждение: ключевые слова плюс проверяемая опора, иначе это реклама."""
    if row["source"] not in ("gmail", "telegram"):
        return False
    body = text_of(row)
    return bool(_SERVICE.search(body)) and bool(invoice_refs(body) or paid_amount(body))
