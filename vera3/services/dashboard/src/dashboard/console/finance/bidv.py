"""Письма банка BIDV: что в них подтверждено самим банком. Без модели, записи и догадок о владельце."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Literal

from vera_shared.money.amounts import parse_money

from dashboard.console.finance import own_accounts

TRANSFER = re.compile(r"(?:interbank|win?thin bidv) transfer receipt", re.I)
CARD = re.compile(r"BIDV - THÔNG BÁO (?P<refund>HOÀN TRẢ |HỦY )?GIAO DỊCH THẺ (?:KHÔNG )?THÀNH CÔNG", re.I)
REFUSED = re.compile(r"không\s+thành\s+công|\bunsuccess|\bnot\s+successful", re.I)
REFERENCE = re.compile(r"\breference\s+number\s*:?\s*([a-z0-9_-]{5,64})\b", re.I)
ACCOUNT = re.compile(r"\bdebit\s+account\b|\btài\s+khoản\s+ghi\s+nợ\b", re.I)
LABEL = re.compile(
    r"(?P<principal>\btransaction\s+amount\b|\bsố\s+tiền\s+giao\s+dịch\b)"
    r"|(?P<fee>\btransaction\s+fee\b|\bphí\s+giao\s+dịch\b)"
    r"|(?P<recipient>\bcredit\s+amount\b|\bsố\s+tiền\s+ghi\s+có\b)", re.I)
ORIGINAL = re.compile(r"\boriginal\s+amount\s*:\s*$", re.I)
WHEN = re.compile(r"\btime\s*:\s*(\d\d/\d\d/\d{4}\s+\d\d:\d\d:\d\d)", re.I)
CARD_NUMBER = re.compile(r"\bcard\s+number\s*:\s*(\w+)", re.I)
APPROVAL = re.compile(r"\bapproval\s+code\s*:\s*([a-z0-9]{4,12})\b", re.I)
BENEFICIARY = re.compile(r"\bbeneficiary\s+name\s*:\s*(.{2,80}?)\s+số\s+tài\s+khoản", re.I | re.S)
DEBITED = re.compile(r"\bdebit\s+account\s*:\s*(\w+)", re.I)
CREDITED = re.compile(r"\bbeneficiary\s+account(?:/\s*card\s+number)?\s*:\s*(\S+)", re.I)
TYPE = re.compile(r"\btransaction\s+type\s*:\s*(.{2,60}?)\s+(?:số\s+tiền|original\s+amount\s*:)", re.I | re.S)
SHOP = re.compile(r"\btại/\s*at\s*:\s*(.{2,80}?)\s+(?:mã|trạng\s+thái)\s+giao\s+dịch", re.I | re.S)

#: Время в письмах вьетнамское. Письма приходят и через неделю, поэтому месяц ищем с запасом.
ZONE = timezone(timedelta(hours=7))
EARLY, LATE = timedelta(days=1), timedelta(days=31)
SENDER = r"@bidv\.com\.vn>?\s*$"
#: Те же две темы, что TRANSFER и CARD, но в синтаксисе, который понимает и база: для отбора писем в запросе.
# В PostgreSQL под локалью C флаг (?i) не меняет регистр вьетнамских букв.
_CARD_SUBJECT = r"bidv - thông báo (?:hoàn trả |hủy )?giao dịch thẻ (?:không )?thành công"
SUBJECT = (r"(?i)^\s*(?:(?:interbank|win?thin bidv) transfer receipt"
           rf"|{_CARD_SUBJECT}|{_CARD_SUBJECT.upper()})\s*$")


@dataclass(frozen=True)
class Letter:
    """Одна операция письма: `index` — её сумма среди найденных в тексте, `skip` — суммы той же операции."""
    kind: Literal["expense", "refund", "unknown"]
    index: int
    skip: frozenset[int] = frozenset()
    fee: int | None = None
    reference: str = ""
    when: datetime | None = None
    party: str = ""
    account: str = ""
    target: str = ""
    code: str = ""  # код подтверждения карты или номер перевода: тот же стоит в выписке
    card: str = ""  # последние 4 цифры карты
    cash: bool = False  # снятие наличных


def _text(pattern: re.Pattern, body: str) -> str:
    found = pattern.search(body)
    return " ".join(found[1].split()) if found else ""


def _when(body: str) -> datetime | None:
    try:
        return datetime.strptime(_text(WHEN, body), "%d/%m/%Y %H:%M:%S").replace(tzinfo=ZONE)
    except ValueError:
        return None


def _principal(body: str, matches: list[re.Match]) -> tuple[int, int, int | None] | None:
    """Positions of the amount, its credit repeat and the fee, even when Gmail folds the bilingual rows."""
    fields: dict[str, list[int]] = {}
    for i, match in enumerate(matches):
        start = matches[i - 1].end() if i else 0
        labels = list(LABEL.finditer(body, max(start, match.start() - 220), match.start()))
        if not labels or labels[-1].lastgroup is None:
            return None
        fields.setdefault(labels[-1].lastgroup, []).append(i)
    principal, recipient, fees = (fields.get(k, []) for k in ("principal", "recipient", "fee"))
    if len(principal) != 1 or len(recipient) != 1 or len(fees) > 1:
        return None
    first, second = principal[0], recipient[0]
    if first >= second or any(not first < fee < second for fee in fees):
        return None
    if not ACCOUNT.search(body, 0, matches[first].start()):
        return None
    amount = parse_money(matches[first])
    if not amount or amount != parse_money(matches[second]):
        return None
    return first, second, fees[0] if fees else None


def _transfer(body: str, matches: list[re.Match]) -> Letter | None:
    found = _principal(body, matches)
    if not found:
        return None
    first, second, fee = found
    number = REFERENCE.search(body, 0, matches[first].start())
    # Имена сторон не доказывают, чьи счета: перевод это или расход, решает `movement` по номерам.
    return Letter("unknown", first, frozenset(i for i in (second, fee) if i is not None), fee=fee,
                  when=_when(body), party=_text(BENEFICIARY, body),
                  account=_text(DEBITED, body), target=_text(CREDITED, body),
                  code=number[1] if number else "",
                  reference=f"bidv:{number[1]}" if number and any(c.isdigit() for c in number[1]) else "")


def _card(body: str, title: re.Match, matches: list[re.Match]) -> Letter | None:
    amounts = [i for i, m in enumerate(matches) if ORIGINAL.search(body, 0, m.start())]
    if len(amounts) != 1:
        return None
    when, card, code = _when(body), _text(CARD_NUMBER, body), _text(APPROVAL, body)
    # Короткий код подтверждения повторяется: один он операцию не различает.
    reference = f"bidv-card:{card}:{code}:{when.isoformat()}" if when and card and code else ""
    return Letter("refund" if title["refund"] else "expense", amounts[0], reference=reference,
                  when=when, party=_text(SHOP, body), account=card,
                  code=code, card=card[-4:] if card[-4:].isdigit() else "", cash=own_accounts.withdrawn(_text(TYPE, body)))


def fingerprint(mailbox: str, number: str) -> str:
    """Банк показывает карту маской, поэтому номер различаем только внутри одного почтового ящика."""
    number = number.strip().casefold()
    return hashlib.sha256(f"bidv:{mailbox}:{number}".encode()).hexdigest() if number else ""


def owned(book: list[dict]) -> frozenset[str]:
    """Свои счета видны по журналу: правка, отмена или архив подтверждения действуют сразу, спор снимает доверие."""
    return own_accounts.read(book).own


def between_own(letter: Letter, mailbox: str, own: frozenset[str]) -> bool:
    """Свой перевод доказывают только оба номера. Незнакомый получатель может оказаться другим своим счётом."""
    return letter.kind == "unknown" and {fingerprint(mailbox, n) for n in (letter.account, letter.target)} <= own


def movement(letter: Letter, mailbox: str, own: frozenset[str]) -> str:
    """Вид операции. Письмо приходит тому, с чьего счёта ушли деньги: не свой перевод и не снятие — это расход."""
    if letter.cash and letter.kind == "expense" or between_own(letter, mailbox, own):
        return "transfer"
    return "expense" if letter.kind == "unknown" and letter.reference else letter.kind


def route(letter: Letter | None, mailbox: str) -> dict[str, str | bool]:
    """Куда ушли деньги: наличные или счёт назначения, его отпечаток и последние цифры для названия."""
    target = letter.target if letter else ""
    return {"cash": bool(letter and letter.cash), "target_key": fingerprint(mailbox, target), "target_end": target[-4:]}


def official(sender: str) -> bool:
    return parseaddr(sender)[1].lower().rpartition("@")[2] == "bidv.com.vn"


def refused(content: str, subject: str, sender: str) -> bool:
    """Отказ виден по теме или тексту, даже если остальное письмо разобрать не удалось."""
    return official(sender) and bool(REFUSED.search(subject) or REFUSED.search(content))


def trusted(when: datetime | None, received: datetime) -> bool:
    return when is not None and -EARLY <= received - when <= LATE


def read(body: str, subject: str, sender: str, matches: list[re.Match]) -> Letter | None:
    if not official(sender):
        return None
    if TRANSFER.fullmatch(subject.strip()):
        return _transfer(body, matches)
    title = CARD.fullmatch(subject.strip())
    return _card(body, title, matches) if title else None
