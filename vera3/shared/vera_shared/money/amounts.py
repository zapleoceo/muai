"""Сумма и валюта в тексте: «$1,500», «1 500 грн», «250000₫». Общая для Финансов и Веры."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

SYMBOLS = {"₫": "VND", "đ": "VND", "₽": "RUB", "€": "EUR", "$": "USD", "₴": "UAH",
           "₸": "KZT", "฿": "THB", "руб": "RUB", "грн": "UAH", "rp": "IDR", "¥": "JPY"}
CODES = r"usd|eur|rub|vnd|idr|thb|uah|kzt|gbp|sgd|cny|jpy|aud|cad|hkd|aed|inr|pln|myr|₫|đ|₽|€|\$|₴|₸|฿|руб|грн|rp|¥"
NUM = r"(?:[0-9]{1,3}(?:[., \u00a0\u202f][0-9]{3})+|[0-9]{1,15})(?:[.,][0-9]{1,2})?"
MONEY = re.compile(
    rf"(?<!\w)(?P<prefix>{CODES})\s*(?P<value>{NUM})(?![0-9])|"
    rf"(?<![\w.,])(?P<amount>{NUM})\s*(?P<suffix>{CODES})(?![a-zа-я])", re.I)
#: Номера карт и счетов, адреса почты и ссылки — в отрывках для агентов не показываем.
MASK = re.compile(r"(?<!\w)(?:\d[ -]?){9,19}(?!\d)|[^\s@]+@[^\s@]+|https?://\S+")


def parse_money(match: re.Match) -> tuple[str, Decimal] | None:
    cur = (match["prefix"] or match["suffix"]).lower()
    value = "".join((match["value"] or match["amount"]).split())
    sep = max(value.rfind("."), value.rfind(","))
    tail = ""
    if sep >= 0 and len(value) - sep <= 3:
        value, tail = value[:sep], "." + value[sep + 1:]
    try:
        amount = Decimal(value.replace(".", "").replace(",", "") + tail)
    except InvalidOperation:
        return None
    if not 0 < amount < 10**15:
        return None
    return SYMBOLS.get(cur, cur.upper()), amount
