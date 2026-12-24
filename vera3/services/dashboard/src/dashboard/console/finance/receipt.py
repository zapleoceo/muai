"""Чек или счёт целиком: одна оплата, её номер и дата факта. Налог, позиции, скидка и копия в PDF — части. Без модели."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from vera_shared.money.amounts import parse_money

from dashboard.console.studio_team import state as st

#: Письма о платеже ищем с запасом: месяц определяет дата факта, а не дата письма.
SUBJECT = r"receipt|payment confirmation|invoice|чек|квитанц|сч[её]т|h[oó][aá] đơn"
DOCUMENT = re.compile(SUBJECT, re.I)
PAID_SUBJECT = re.compile(r"receipt|payment confirmation|чек|квитанц", re.I)
OTHER_SUBJECT = re.compile(r"refund|возврат|unsuccessful|declined|failed|отклон|statement|выписк", re.I)
PAID = re.compile(r"(?:(?<!\w)(?:amount paid|total paid|total charged|total payment amount|итого оплачено|всего оплачено|bạn trả)\s*[:=]?"
                  r"|(?<!\w)paid\s*:)\s*$", re.I)
TOTAL = re.compile(r"(?<![\w-])(?<!sub )(?:grand total|total|итого|всего|усього|tổng cộng)(?:\s*\([^()\n]{1,30}\))?\s*[:=]?\s*$", re.I)
DUE = re.compile(r"(?:amount due|total due|balance due|сумма к оплате|итого к оплате|cần thanh toán)\s*[:=]?\s*$", re.I)
MOVED = re.compile(r"(?:charged|debited|refunded|списан[оаы]?|оплачен[оаы]?|возврат)\s*[:=]?\s*$", re.I)
MARK = r"(?:number|no\.|no(?!\w)|id(?!\w)|code|номер|#|№)"
NUMBERS = {kind: re.compile(rf"(?<!\w)(?:{words})\s*[:#№]?\s*(?=[\w.‐-―-]*\d)([a-z0-9][a-z0-9.‐-―-]{{3,40}})(?<!\.)", re.I)
           for kind, words in (("receipt", rf"(?:receipt|чека?|квитанци[ия])\s*{MARK}|номер чека"),
                               ("payment", rf"(?:transaction|payment|операци[ия]|транзакци[ия]|платежа?)\s*{MARK}|номер (?:операции|платежа)"),
                               ("order", rf"(?:booking|order|pesanan|заказа?)\s*{MARK}|номер (?:заказа|замовлення)|mã đơn hàng|kode booking"),
                               ("invoice", rf"(?:invoice|сч[её]та?)\s*{MARK}"))}
MONTHS = {name: i for i, names in enumerate((
    "jan|янв", "feb|фев", "mar|мар", "apr|апр", "may|mei|мая|май", "jun|июн", "jul|июл", "aug|agu|авг", "sep|сен",
    "oct|okt|окт", "nov|ноя", "dec|des|дек"), 1) for name in names.split("|")}
WORD = "(" + "|".join(MONTHS) + r")[a-zа-я]*\.?"
STATED = re.compile(
    r"(?:date paid|paid on|paid|payment date|дата оплаты|оплачено|tanggal \| waktu)\s*:?\s*(?:"
    rf"(?P<m1>{WORD})\s+(?P<d1>\d\d?),?\s+(?P<y1>\d{{4}})|(?P<d2>\d\d?)\s+(?P<m2>{WORD})\s+(?P<y2>\d{{4}}|\d\d)(?!\d)"
    r"|(?P<y3>\d{4})-(?P<m3>\d\d)-(?P<d3>\d\d)|(?P<d4>\d\d)\.(?P<m4>\d\d)\.(?P<y4>\d{4}))", re.I)
EARLY, LATE = timedelta(days=1), timedelta(days=31)


@dataclass(frozen=True)
class Receipt:
    """`index` — сумма оплаты среди найденных в тексте, None — денег не двигалось; `same` — её повторы, `parts` — остальные."""
    paid: bool
    index: int | None
    same: frozenset[int] = frozenset()
    parts: frozenset[int] = frozenset()
    number: str = ""
    invoice: str = ""
    when: datetime | None = None


@dataclass
class _Found:
    values: dict[tuple, list[int]] = field(default_factory=dict)
    zero: bool = False


def _find(label: re.Pattern, body: str, matches: list[re.Match], active: list[int]) -> _Found:
    found = _Found()
    for i in active:
        start = max(matches[i - 1].end() if i else 0, matches[i].start() - 60)
        if not label.search(body[start:matches[i].start()].rstrip(" \t\r\n\xa0")):
            continue
        if money := parse_money(matches[i]):
            found.values.setdefault(money, []).append(i)
        else:
            found.zero = True
    return found


def _numbers(kind: str, text: str) -> dict[str, str]:
    """В письме номер с дефисами, в приложенном PDF без них. Номер операции остаётся как есть: им же подписаны уведомления."""
    found = {re.sub(r"[^a-z0-9]", "", m[1].casefold()): m[1] for m in NUMBERS[kind].finditer(text)}
    return found if kind == "payment" else {key: key for key in found}


def _when(body: str) -> datetime | None:
    if not (m := STATED.search(body)):
        return None
    g = m.groupdict()
    n = next(n for n in "1234" if g["d" + n])
    month, year = g["m" + n], int(g["y" + n])
    try:
        return datetime.combine(datetime(year + 2000 * (year < 100), MONTHS.get(month[:3].lower()) or int(month),
                                         int(g["d" + n])), time(12), st.TZ)
    except ValueError:
        return None


def trusted(when: datetime, received: datetime) -> bool:
    return -EARLY <= received - when <= LATE


def read(body: str, subject: str, matches: list[re.Match], quoted: set[int]) -> Receipt | None:
    """None — не чек одной оплаты: такие суммы разбираются по одной, как раньше."""
    head = subject + "\n" + body[:300]
    if not DOCUMENT.search(head) or OTHER_SUBJECT.search(subject):
        return None
    active = [i for i in range(len(matches)) if i not in quoted]
    text = subject + "\n" + (body[:matches[min(quoted)].start()] if quoted else body)
    numbers = {kind: _numbers(kind, text) for kind in NUMBERS}
    # Две оплаты в одном письме: у каждой свой номер.
    if any(len(numbers[kind]) > 1 for kind in ("receipt", "payment")):
        return None
    number = next((min(numbers[k].values()) for k in ("receipt", "payment", "order", "invoice") if len(numbers[k]) == 1), "")
    invoice = min(numbers["invoice"]) if len(numbers["invoice"]) == 1 else ""
    found, paid = _find(PAID, body, matches, active), True
    if not found.values and not found.zero:
        due = _find(DUE, body, matches, active)
        if due.values:
            found, paid = due, False
        elif PAID_SUBJECT.search(head):
            found = _find(TOTAL, body, matches, active)
    if found.zero and not found.values:
        return Receipt(paid, None, parts=frozenset(active))
    if len(found.values) != 1:
        return None
    (total, places), = found.values.items()
    if len(places) > 1 and not number:
        return None  # без номера не доказать, что это повтор, а не вторая такая же оплата
    moved = _find(MOVED, body, matches, active).values
    if any(money[0] == total[0] and i not in places for money, hits in moved.items() for i in hits):
        return None  # другая валюта — это та же оплата, пересчитанная банком
    same = {i for i in active if parse_money(matches[i]) == total}
    return Receipt(paid, places[0], frozenset(same), frozenset(active) - same, number, invoice, _when(text))
