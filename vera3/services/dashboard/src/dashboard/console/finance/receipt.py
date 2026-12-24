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
MOVED = re.compile(r"(?:charged|debited|refunded|received|payment(?: of)?|instal?lment(?: \d+(?: of \d+)?)?|взнос|предоплата|списан[оаы]?|оплачен[оаы]?|возврат)\s*[:=]?\s*$", re.I)
SEVERAL = re.compile(r"instal?lment|взнос|рассрочк|предоплат|partial payment|\bdeposit\b|\bbalance paid\b|\b\d+ of \d+ payments", re.I)
_MOVE = (r"(?:paid|charged|debited|spent|credited|refunded|received|списан[оаы]?|оплачен[оаы]?|зачислен[оаы]?|возвращен[оаы]?|"
         r"оплатил[аи]?|заплатил[аи]?|потратил[аи]?|отдал[аи]?|перев[её]л[аи]?|đã thanh toán|bạn trả|ghi nợ|ghi có)")
_LINK = (r"(?:you|us|your|the|a|total|of|only|just|exactly|card|account|balance|from|with|using|to|sum|amount|"
         r"вам|вас|всего|ровно|с|со|на|карты?|карту|карте|сч[её]та?|баланса|сумм[аыу])")
BEFORE = re.compile(rf"(?<!\w){_MOVE}(?:\s+{_LINK}(?!\w)){{0,5}}\s*[:=+−–—-]?\s*$", re.I)
AFTER = re.compile(rf"\s*(?:(?:was|were|has been|have been|is|успешно)\s+)?{_MOVE}(?!\w)(?!\s+(?:monthly|per|every|each|ежемесячно))", re.I)
NOT_YET = re.compile(r"(?:(?<!\w)(?:will|would|may|can|could|might|must|should|to|not|never|if|unless|until|get|gets|getting|earn|"
                     r"не|если|буд[уе]т)|n['’]t|['’]ll)(?:\s+(?:you|we|вы|be|been|have|has|already|get|уже))*\s*$", re.I)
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
STRONG, UNIQUE = ("receipt", "payment"), 8
EARLY, LATE = timedelta(days=1), timedelta(days=31)


@dataclass(frozen=True)
class Receipt:
    """`index` — сумма оплаты среди найденных в тексте, None — денег не двигалось; `same` — её повторы, `parts` — остальные."""
    paid: bool
    index: int | None
    same: frozenset[int] = frozenset()
    parts: frozenset[int] = frozenset()
    number: str = ""
    kind: str = ""  # receipt | payment | order | invoice
    invoice: str = ""
    when: datetime | None = None

    def identity(self, seller: str) -> str:
        """Доказанный номер оплаты для склейки писем одного отправителя. Пусто — письма остаются отдельными строками.

        По одному заказу, брони или счёту платят несколько раз, даже в один день: их номер оплату не доказывает.
        """
        if self.kind not in STRONG or not seller:
            return ""
        day = self.when.date().isoformat() if self.when else ""
        if len(self.number) < UNIQUE:
            return ":".join((self.kind, seller, self.number, day)) if day else ""
        return ":".join((self.kind, seller, self.number))


def stated(line: str, after: str) -> bool:
    """Рядом с суммой прямо сказано, что деньги прошли: «You paid 5 USD», «5 USD списано». «Will be charged» — ещё нет."""
    if AFTER.match(after):
        return True
    m = BEFORE.search(line)
    return bool(m) and not NOT_YET.search(line[:m.start()])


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


def _when(m: re.Match) -> datetime | None:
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
    days = {when for m in STATED.finditer(text) if (when := _when(m))}
    if len(days) > 1:
        return None
    kind = next((k for k in (*STRONG, "order", "invoice") if len(numbers[k]) == 1), "")
    number = min(numbers[kind].values()) if kind else ""
    invoice = min(numbers["invoice"]) if len(numbers["invoice"]) == 1 else ""
    found, paid = _find(PAID, body, matches, active), True
    repeats = kind in STRONG
    if not found.values:
        due = _find(DUE, body, matches, active)
        if due.values:
            found, paid, repeats = due, False, bool(number)
        elif not found.zero and PAID_SUBJECT.search(head):
            found, repeats = _find(TOTAL, body, matches, active), bool(number)
    moved = _find(MOVED, body, matches, active).values
    if found.zero and not found.values and not moved:
        return Receipt(paid, None, parts=frozenset(active))
    if len(found.values) != 1:
        return None
    (total, places), = found.values.items()
    if len(places) > 1 and (not repeats or SEVERAL.search(text)):
        return None  # без номера чека не доказать, что это повтор, а не вторая такая же оплата
    told = {i for i in active if parse_money(matches[i]) and stated(
        body[max(matches[i-1].end() if i else 0, matches[i].start()-95):matches[i].start()].rstrip().split("\n")[-1], "")}
    for i in told:
        moved.setdefault(parse_money(matches[i]), []).append(i)
    if any(money[0] == total[0] and i not in places for money, hits in moved.items() for i in hits):
        return None  # другая валюта — это та же оплата, пересчитанная банком
    same = {i for i in active if parse_money(matches[i]) == total}
    return Receipt(paid, places[0], frozenset(same), frozenset(active) - same, number, kind, invoice,
                   min(days, default=None))
