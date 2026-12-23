"""Письма банка BIDV: что в них подтверждено самим банком. Без модели, записи и догадок о владельце."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import parseaddr
from typing import Literal

from vera_shared.graph.repo import get_entity
from vera_shared.links.context_data import owner_entity_id
from vera_shared.money.amounts import parse_money

TRANSFER = re.compile(r"(?:interbank|win?thin bidv) transfer receipt", re.I)
CARD = re.compile(r"BIDV - THÔNG BÁO (?P<refund>HOÀN TRẢ )?GIAO DỊCH THẺ (?P<declined>KHÔNG )?THÀNH CÔNG", re.I)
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
CARDHOLDER = re.compile(r"\bname\s+of\s+cardholder\s*:\s*(.{2,80}?)\s+giao\s+dịch/", re.I | re.S)
CUSTOMER = re.compile(r"\bdear\s+valued\s+customer\s*:\s*(.{2,80}?)\s+BIDV\b", re.I | re.S)
BENEFICIARY = re.compile(r"\bbeneficiary\s+name\s*:\s*(.{2,80}?)\s+số\s+tài\s+khoản", re.I | re.S)
SHOP = re.compile(r"\btại/\s*at\s*:\s*(.{2,80}?)\s+(?:mã|trạng\s+thái)\s+giao\s+dịch", re.I | re.S)


@dataclass(frozen=True)
class Letter:
    """Одна операция письма: `index` — её сумма среди найденных в тексте, `skip` — суммы той же операции."""
    kind: Literal["expense", "refund", "transfer"]
    index: int
    skip: frozenset[int] = frozenset()
    declined: bool = False
    reference: str = ""
    when: datetime | None = None
    holder: str = ""
    party: str = ""


def _text(pattern: re.Pattern, body: str) -> str:
    found = pattern.search(body)
    return " ".join(found[1].split()) if found else ""


def _when(body: str) -> datetime | None:
    try:
        return datetime.strptime(_text(WHEN, body), "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return None


def _principal(body: str, matches: list[re.Match]) -> tuple[int, frozenset[int]] | None:
    """The transfer amount and the repeats of it, even when Gmail folds the bilingual rows."""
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
    return first, frozenset([second, *fees])


def _transfer(body: str, matches: list[re.Match]) -> Letter | None:
    found = _principal(body, matches)
    if not found:
        return None
    first, skip = found
    number = REFERENCE.search(body, 0, matches[first].start())
    holder, party = _text(CUSTOMER, body), _text(BENEFICIARY, body)
    own = holder and holder.casefold() == party.casefold()
    return Letter("transfer" if own else "expense", first, skip, when=_when(body), holder=holder, party=party,
                  reference=f"bidv:{number[1]}" if number and any(c.isdigit() for c in number[1]) else "")


def _card(body: str, title: re.Match, matches: list[re.Match]) -> Letter | None:
    amounts = [i for i, m in enumerate(matches) if ORIGINAL.search(body, 0, m.start())]
    if len(amounts) != 1:
        return None
    when, card, code = _when(body), _text(CARD_NUMBER, body), _text(APPROVAL, body)
    # Короткий код подтверждения повторяется: один он операцию не различает.
    reference = f"bidv-card:{card}:{code}:{when.isoformat()}" if when and card and code else ""
    return Letter("refund" if title["refund"] else "expense", amounts[0], declined=bool(title["declined"]),
                  reference=reference, when=when, holder=_text(CARDHOLDER, body), party=_text(SHOP, body))


def read(body: str, subject: str, sender: str, matches: list[re.Match]) -> Letter | None:
    if parseaddr(sender)[1].lower().rpartition("@")[2] != "bidv.com.vn":
        return None
    if TRANSFER.fullmatch(subject.strip()):
        return _transfer(body, matches)
    title = CARD.fullmatch(subject.strip())
    return _card(body, title, matches) if title else None


def belongs(holder: str, owner: frozenset[str]) -> bool:
    """Все слова имени из письма есть в имени владельца. Одной общей фамилии мало: у родных она та же."""
    words = set(holder.casefold().split())
    return len(words) > 1 and words <= owner


async def owner_words() -> frozenset[str]:
    ident = await owner_entity_id()
    entity = await get_entity(ident) if ident else None
    return frozenset(entity.name.casefold().split()) if entity else frozenset()
