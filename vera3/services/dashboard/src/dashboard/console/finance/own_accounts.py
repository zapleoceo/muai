"""Список счетов владельца. Отдельного хранилища нет: счёт знает журнал, где он уже назван своим или чужим.

Счёт из письма банка узнаётся по отпечатку номера (`account_key`), внесённый вручную — по названию. «Наличные» — такой же
счёт: снятие в банкомате пополняет его переводом, трата наличными списывает с него.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

CASH = "Наличные"
BANK = "BIDV"
ANOTHER = "Другой свой счёт"
SELF, OTHER, UNKNOWN = "self", "other", "unknown"
ACCOUNT_QUESTION = "account"
Row = dict[str, Any]
_WITHDRAWN = re.compile(r"\batm\b|банкомат|(?:сняти|знятт|видач|выдач)\w*\s+(?:наличн|готівк)|rút\s+tiền|\bcash\s+(?:withdrawal|advance)|\bwithdrawal\b", re.I)
_FEE = re.compile(r"комисс|коміс|\b(?:fees?|commission|phí)\b", re.I)


def withdrawn(text: str | None, *, atm: bool = False) -> bool:
    """Банк назвал операцию снятием наличных."""
    return not _FEE.search(text or "") and (atm or bool(_WITHDRAWN.search(text or "")))


def _name(row: Row) -> str:
    return (row.get("account") or "").strip().casefold()


def _live(row: Row) -> bool:
    return bool(row.get("kind")) and not row.get("archived") and not row.get("reopened")


def unclear(row: Row) -> bool:
    parties = row.get("payer"), row.get("account_owner")
    return UNKNOWN in parties and OTHER not in parties


def answerable(row: Row) -> bool:
    return _live(row) and unclear(row)


@dataclass(frozen=True)
class Accounts:
    own: frozenset[str] = frozenset()
    foreign: frozenset[str] = frozenset()
    own_names: frozenset[str] = frozenset()
    titles: Mapping[str, str] = field(default_factory=dict)  # отпечаток номера → название из журнала

    def owner(self, row: Row) -> str:
        key = row.get("account_key")
        if key:
            return SELF if key in self.own else OTHER if key in self.foreign else UNKNOWN
        return SELF if _name(row) in self.own_names else UNKNOWN

    def title(self, key: str, end: str = "", other: str = "") -> str:
        """Название счёта. `end` — последние цифры номера: они различают два счёта, названных одинаково."""
        name = self.titles.get(key) or BANK
        if name.casefold() != other.casefold():
            return name
        return f"{name} ··{end}" if end else ANOTHER


def read(book: Iterable[Row]) -> Accounts:
    """Своим счёт делает только запись, где владелец и плательщик названы своими. Спор снимает доверие: назван и своим, и чужим — владельца спросят снова."""
    keys: dict[str, set[str]] = {SELF: set(), OTHER: set()}
    names: dict[str, set[str]] = {SELF: {CASH.casefold()}, OTHER: set()}
    titles: dict[str, str] = {}
    for row in sorted(filter(_live, book), key=lambda r: r.get("at") or ""):
        owner, payer = row.get("account_owner"), row.get("payer")
        said = OTHER if owner == OTHER else SELF if owner == payer == SELF else ""
        if (row.get("by") == "bank" or row.get("owner_inferred")) and not row.get("owner_answer"):
            continue
        sides = [(row.get("account_key"), row.get("account"))]
        if said == SELF and row["kind"] == "transfer" and row.get("by") != "bank":
            sides.append((row.get("target_key"), row.get("target")))
        for key, title in sides:
            if key and title:
                titles[key] = title
            if key and said:
                keys[said].add(key)
            elif said and title:
                names[said].add(title.strip().casefold())
    return Accounts(frozenset(keys[SELF] - keys[OTHER]), frozenset(keys[OTHER] - keys[SELF]),
                    frozenset(names[SELF] - names[OTHER]), titles)


def _group(row: Row) -> str:
    if key := row.get("account_key"):
        return f"key:{key}"
    return f"name:{_name(row)}" if _name(row) else f"id:{row['id']}"


def same(row: Row, other: Row) -> bool:
    return _group(row) == _group(other)


def mark(operations: list[Row], accounts: Accounts) -> None:
    """Один вопрос «это ваш счёт?» на неизвестный счёт: его несёт самая свежая запись, остальные просто считаются."""
    asked = set()
    for row in sorted((r for r in operations if r.get("origin") == "ledger" and unclear(r)),
                      key=lambda r: (r["movement_day"], r["id"]), reverse=True):
        if _group(row) not in asked and (not row.get("account_key") or accounts.owner(row) != SELF):
            asked.add(_group(row))
            row["asks"] = ACCOUNT_QUESTION
