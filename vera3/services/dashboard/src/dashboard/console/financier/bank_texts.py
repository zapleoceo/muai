"""Что банк сам написал об операции. Чистая функция: совпадает вся фраза или точный код бюджета, иначе None."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class BankText:
    kind: str
    explanation: str
    note: str | None = None


_LATE = r"(?:прост?рочен(?:ня|ие)|прост?рочку)"
_FEE = r"(?:(?:штраф|пеня|неустойка|комісія|комиссия|плата|відповідальність) )?"
_MONTH = (r"(?:січень|лютий|березень|квітень|травень|червень|липень|серпень|вересень|жовтень|листопад|грудень)"
          r"(?: \d{4}(?: року)?)?")
_LOAN = (r"(?:(?:по |за )?кредит(?:у|ом|а)|(?:по |за )?кредитн\w+ (?:платеж\w*|карт\w*|договор\w*|ліміт\w*|лимит\w*)"
         r"|(?:обов'язкового|обязательного|мінімального|минимального|щомісячного|ежемесячного) платеж[уа])")
_PERCENT = r"(?:відсотк(?:и|ів)|процент(?:и|ы|ів|ов))"
_TAIL = (r"(?:,? (?:згідно (?:з |із )?|согласно |за |по )?договор(?:ом|у|а)(?: (?:№ ?)?[\w/-]+)?)?"
         r"(?: (?:від|от|за) [\d./-]+)?[ .]*")
_LATE_LOAN = BankText("late_loan", "Плата за просрочку по кредиту")
_BREACH = BankText("breach", "Плата за нарушение обязательства")
_LATE_FEE = BankText("late_fee", "Плата за просрочку платежа")
_INTEREST = BankText("interest", "Проценты, начисленные банком")
_CHARGES = tuple((re.compile(pattern + _TAIL), found) for pattern, found in (
    (rf"{_FEE}(?:за )?{_LATE} (?:(?:платеж\w*|оплати|оплаты|сплати|погашення|погашения) )?{_LOAN}", _LATE_LOAN),
    (r"(?:штраф|пеня|неустойка) (?:по кредиту|за кредитом)", _LATE_LOAN),
    (rf"{_FEE}(?:за )?(?:порушення|нарушение|невиконання|неисполнение|несвоєчасне виконання"
     rf"|несвоевременное исполнение|{_LATE}(?: виконання| исполнения)?)"
     r" (?:(?:кредитн|грошов|денежн|договірн|договорн)\w+ )?(?:зобов'язан(?:ня|ь)|обязательств(?:а)?)"
     r"(?: по кредиту| за кредитом| за кредитним договором| по кредитному договору)?", _BREACH),
    (r"(?:штраф|пеня) за порушення погашення заборгованості", _BREACH),
    (r"(?:credit card |loan )?(?:late (?:payment )?|overdue (?:payment )?)(?:fee|charge|penalty)", _LATE_FEE),
    (rf"(?:(?:нараховані|нараховано|сплата|списання|начисленные|начислены|уплата|списание) )?{_PERCENT}"
     r" (?:за |по )?(?:користування |пользование )?"
     r"(?:кредит(?:у|ом|а)|кредитн\w+ (?:ліміт\w*|лимит\w*|кошт\w*|средств\w*)|овердрафт(?:у|ом|а)?)", _INTEREST),
    (rf"списання відсотків (?:за {_MONTH}|кредит до завтра на \d{{1,3}} (?:день|дні|днів))", _INTEREST),
    (r"(?:loan |credit card |overdraft )?interest charge[sd]?|(?:loan|overdraft) interest", _INTEREST),
))
_BANK = re.compile(r"(?:^|.*\W)\w*(?:банк|bank)(?:\W.*)?")
_OFFICE = re.compile(r"(?:гук|гу дпс|головне управління дпс)(?=\W).*[ /,;](\d{8})")
_NOTE = "Период и плательщик в тексте банка не указаны"
_TAXES = {code: BankText(f"tax_{code}", text, _NOTE) for code, text in (
    ("18050400", "Единый налог"),
    ("11011700", "Военный сбор предпринимателя"),
    ("71040000", "Единый социальный взнос"),
)}


# Банк пишет «сiчень» с латинской i. Слово целиком из латиницы не меняется.
_MIXED = re.compile(r"\w*[а-яёіїєґ]\w*")
_CYRILLIC = str.maketrans("icoeapx", "ісоеарх")


def _plain(value: Any) -> str:
    text = re.sub(r"[’‘ʼ`′]", "'", " ".join(str(value or "").split())).casefold()
    return _MIXED.sub(lambda word: word[0].translate(_CYRILLIC), text)


def _charge(text: str) -> BankText | None:
    return next((found for pattern, found in _CHARGES if pattern.fullmatch(text)), None)


def recognise(tx: Mapping[str, Any]) -> BankText | None:
    """Плата банку распознаётся, только если второе поле пустое, повторяет её или называет банк.

    Для налога второе поле пустое или повторяет контрагента: код бюджета называет счёт, а не назначение платежа.
    """
    if Decimal(str(tx["amount"])) >= 0:
        return None
    party, description = _plain(tx.get("counterparty_raw")), _plain(tx.get("description"))
    office = _OFFICE.fullmatch(party or description)
    if office:
        return _TAXES.get(office[1]) if not party or party.startswith(description) else None
    fields = [text for text in (party, description) if text]
    found = [_charge(text) for text in fields]
    named = {charge for charge in found if charge}
    if len(named) != 1 or any(not charge and not _BANK.fullmatch(text)
                              for text, charge in zip(fields, found, strict=True)):
        return None
    return named.pop()
