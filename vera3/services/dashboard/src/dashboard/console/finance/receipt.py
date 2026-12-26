"""Главная сумма чека или счёта, её номер и день оплаты. Остальные суммы письма не теряются, их складывает `letter_fold.fold`."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from vera_shared.money.amounts import parse_money

from dashboard.console.studio_team import state as st

DOCUMENT = re.compile(r"receipt|payment confirmation|invoice|чек|квитанц|сч[её]т|h[oó][aá] đơn", re.I)
PAID_SUBJECT = re.compile(r"receipt|payment confirmation|чек|квитанц", re.I)
OTHER_SUBJECT = re.compile(r"refund|возврат|unsuccessful|declined|failed|отклон|statement|выписк", re.I)
PAID = re.compile(r"(?:(?<!\w)(?:amount paid|total paid|total charged|total payment amount|итого оплачено|всего оплачено|bạn trả)\s*[:=]?"
                  r"|(?<!\w)paid\s*:)\s*$", re.I)
TOTAL = re.compile(r"(?<![\w-])(?<!sub )(?:grand total|total|итого|всего|усього|tổng cộng)(?:\s*\([^()\n]{1,30}\))?\s*[:=]?\s*$", re.I)
DUE = re.compile(r"(?:amount due|total due|balance due|сумма к оплате|итого к оплате|cần thanh toán)\s*[:=]?\s*$", re.I)
_MOVE = (r"(?:paid|charged|debited|spent|credited|refunded|received|списан[оаы]?|оплачен[оаы]?|зачислен[оаы]?|возвращен[оаы]?|"
         r"оплатил[аи]?|заплатил[аи]?|потратил[аи]?|покупка|you paid(?:\s+[\w.&'-]+){1,3}|отдал[аи]?|перев[её]л[аи]?|đã thanh toán|bạn trả|ghi nợ|ghi có)")
_LINK = (r"(?:you|us|your|the|a|total|of|only|just|exactly|card|account|balance|from|with|using|by|via|visa|mastercard|to|sum|amount|"
         r"вам|вас|всего|ровно|с|со|на|карты?|карту|карте|картой|сч[её]та?|баланса|сумм[аыу])")
BEFORE = re.compile(rf"(?<!\w){_MOVE}(?:\s+{_LINK}(?!\w)){{0,5}}\s*[:=+−–—-]?\s*$", re.I)
AFTER = re.compile(rf"\s*(?:(?:was|were|has been|have been|is|успешно)\s+)?{_MOVE}(?!\w)(?!\s+(?:monthly|per|every|each|ежемесячно))", re.I)
NOT_YET = re.compile(r"(?:(?<!\w)(?:will|would|may|can|could|might|must|should|to|not|never|if|unless|until|get|gets|getting|earn|"
                     r"не|если|буд[уе]т)|n['’]t|['’]ll)(?:\s+(?:you|we|вы|be|been|have|has|already|get|уже))*\s*$", re.I)
MARK = r"(?:number|no\.|no(?!\w)|id(?!\w)|номер|#|№)"
NUMBERS = {kind: re.compile(rf"(?<!\w)(?:{words})\s*[:#№]?\s*(?=[\w.‐-―-]*\d)([a-z0-9][a-z0-9.‐-―-]{{3,40}})(?<!\.)", re.I)
           for kind, words in (("receipt", rf"(?:receipt|чека?|квитанци[ия])\s*{MARK}|номер чека"),
                               ("payment", rf"(?:transaction|payment|операци[ия]|транзакци[ия]|платежа?)\s*{MARK}|номер (?:операции|платежа)"),
                               ("order", rf"(?:booking|order|pesanan|заказа?)\s*(?:code|{MARK})|номер (?:заказа|замовлення)|mã đơn hàng|kode booking"),
                               ("invoice", rf"(?:invoice|сч[её]та?)\s*{MARK}"))}
MONTHS = {name: i for i, names in enumerate((
    "jan|янв", "feb|фев", "mar|мар", "apr|апр", "may|mei|мая|май", "jun|июн", "jul|июл", "aug|agu|авг", "sep|сен",
    "oct|okt|окт", "nov|ноя", "dec|des|дек"), 1) for name in names.split("|")}
WORD = "(" + "|".join(MONTHS) + r")[a-zа-я]*\.?"
_DATE = (
    rf"(?:(?P<m1>{WORD})\s+(?P<d1>\d\d?),?\s+(?P<y1>\d{{4}})|(?P<d2>\d\d?)\s+(?P<m2>{WORD})\s+(?P<y2>\d{{4}}|\d\d)(?!\d|[:.]\d)"
    r"|(?P<y3>\d{4})-(?P<m3>\d\d)-(?P<d3>\d\d)|(?P<d4>\d\d)\.(?P<m4>\d\d)\.(?P<y4>\d{4}))")
PAID_ON = r"date paid|paid on|paid|payment date|дата оплаты|оплачено|tanggal \| waktu"
STATED = re.compile(rf"(?:{PAID_ON})\s*:?\s*" + _DATE, re.I)
DATED = re.compile(r"(?<!\d)" + _DATE, re.I)
#: Письмо может назвать день оплаты в соседнем месяце: такие письма ищем с запасом.
QUOTED = r"(^|\n)[ \t]*>"
DAYS = rf"(?i){PAID_ON}|{QUOTED}"
EARLY, LATE = timedelta(days=1), timedelta(days=31)


@dataclass(frozen=True)
class Receipt:
    """`index` — главная сумма среди найденных в тексте, None — денег не двигалось. `number` — только чека или операции."""
    paid: bool
    index: int | None
    number: str = ""
    known: str = ""  # любой номер, в том числе заказа или счёта: для пометки о повторе
    when: datetime | None = None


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


def numbers(kind: str, text: str) -> set[str]:
    """В письме номер с дефисами, в приложенном PDF без них."""
    return {re.sub(r"[^a-z0-9]", "", m[1].casefold()) for m in NUMBERS[kind].finditer(text)}


def _when(m: re.Match) -> datetime | None:
    g = m.groupdict()
    n = next(n for n in "1234" if g["d" + n])
    month, year = g["m" + n], int(g["y" + n])
    try:
        return datetime.combine(datetime(year + 2000 * (year < 100), MONTHS.get(month[:3].lower()) or int(month),
                                         int(g["d" + n])), time(12), st.TZ)
    except ValueError:
        return None


def _depth(line: str) -> int:
    return re.match(r"[ \t>]*", line)[0].count(">")


def quote(body: str, start: int) -> tuple[str, int]:
    """Цитата вокруг суммы без знаков «>» и место суммы в ней: по ним узнаётся та же цитата в другом письме."""
    lines, n = body.split("\n"), body.count("\n", 0, start)
    first = last = n
    while first and _depth(lines[first-1]) == _depth(lines[n]):
        first -= 1
    while last + 1 < len(lines) and _depth(lines[last+1]) == _depth(lines[n]):
        last += 1
    before = "\n".join([*lines[first:n], lines[n][:start - body.rfind("\n", 0, start) - 1]])
    text = "\n".join(line.lstrip(" \t>") for line in lines[first:last+1])
    return " ".join(text.split()).casefold(), len(re.sub(r"[\s>]", "", before))


def quoted_on(body: str, start: int) -> tuple[datetime | None, str]:
    """День и текст шапки цитаты («On Mon, Dec 1, 2025 … wrote:»): она стоит над цитатой и на один «>» мельче."""
    lines = body[:start].split("\n")
    above = [line.strip(" \t\r>") for line in lines[:-1] if line.strip(" \t\r>") and _depth(line) == _depth(lines[-1]) - 1]
    for i in range(len(above) - 1, -1, -1):
        for k in range(i, max(-1, i - 3), -1) if above[i].endswith(":") else ():
            if m := DATED.search(header := " ".join(" ".join(above[k:i+1]).split())):
                return _when(m), header.casefold()
    return None, ""


def paid_on(text: str) -> datetime | None:
    """День оплаты, который назван рядом со словом об оплате. Несколько разных дней — не знаем."""
    days = {when for m in STATED.finditer(text) if (when := _when(m))}
    return days.pop() if len(days) == 1 else None


def trusted(when: datetime, received: datetime) -> bool:
    return -EARLY <= received - when <= LATE


def read(body: str, subject: str, matches: list[re.Match], quoted: set[int]) -> Receipt | None:
    """None — главной суммы нет, каждая сумма письма остаётся своей строкой."""
    head = subject + "\n" + body[:300]
    if OTHER_SUBJECT.search(subject):
        return None
    active = [i for i in range(len(matches)) if i not in quoted]
    text = subject + "\n" + (body[:matches[min(quoted)].start()] if quoted else body)
    names = {kind: numbers(kind, text) for kind in NUMBERS}
    known = next((min(names[k]) for k in ("invoice", "receipt", "payment", "order") if len(names[k]) == 1), "")
    found, paid = _find(PAID, body, matches, active), True
    if not found.values and DOCUMENT.search(head):
        if (due := _find(DUE, body, matches, active)).values:
            found, paid = due, False
        elif not found.zero and PAID_SUBJECT.search(head):
            found = _find(TOTAL, body, matches, active)
            if not known and any(len(places) > 1 for places in found.values.values()):
                return None  # «Билет А, итого 30. Билет Б, итого 30»: без номера это не повтор одного итога
    number = next((min(names[k]) for k in ("receipt", "payment") if len(names[k]) == 1), "")
    facts = {"number": number, "known": known, "when": paid_on(text)}
    if found.zero and not found.values:
        return Receipt(paid, None, **facts)
    return Receipt(paid, next(iter(found.values.values()))[0], **facts) if len(found.values) == 1 else None
