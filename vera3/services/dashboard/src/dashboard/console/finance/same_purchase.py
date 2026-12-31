"""Несколько строк об одной покупке: письмо о платеже, чек продавца, списание по выписке. Связь записывает владелец,
агент или код операции банка; она хранится отдельно, проводки не меняются. Видны все строки, в суммах одна."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Any

from dashboard.console.finance import (
    agent_pair_evidence,
    fx_days,
    ledger,
    merchant_evidence,
    merchant_payment,
)
from dashboard.console.finance.ledger import moved_on, ref
from dashboard.console.studio_team import state as st

STORE = "finance_pairs"
NEAR = 3  # дней между письмом о платеже и списанием
SPREAD = Decimal("0.01")  # курс списания банка отличается от рыночного за тот же день меньше чем на процент
IN, OUT = ("income", "refund", "receivable"), ("expense", "bill", "payable")
LETTER, RECEIPT, CHARGE, STATEMENT = "letter", "receipt", "charge", "statement"
BANK = "bank"
ID = "id:"
Row = dict[str, Any]


@dataclass(frozen=True)
class Known:
    """Записанные решения о парах и курсы дней: без них суммы не посчитать."""
    docs: list[Row] = field(default_factory=list)
    days: fx_days.Days = field(default_factory=dict)
    active_day: str = ""
    evidence: dict[str, dict[str, str]] = field(default_factory=dict)


async def known(book: list[Row] | None = None) -> Known:
    docs = await st.rows(STORE)
    evidence = await merchant_evidence.fields(book) if book else {}
    if book:
        enriched = [{**r, **evidence.get(r["id"], {})} for r in book]
        evidence |= await agent_pair_evidence.fields(docs, enriched, [])
    return Known(docs, await fx_days.load(), await ledger.active_day(), evidence)


def key(one: str, two: str) -> str:
    return sha256("|".join(sorted((one, two))).encode()).hexdigest()


def letter(row: Row) -> bool:
    return row["id"].startswith("evt-") and row.get("repeat") != "monthly"


def sort(row: Row) -> str:
    """Письмо банка с номером операции, чек или письмо без него, внесённое списание, строка выписки. У одной покупки
    каждого не больше одного, кроме чеков: два номера банка или два списания — это две операции."""
    if row.get("origin") == "statement":
        return STATEMENT
    if not letter(row):
        return CHARGE
    proof = row.get("proof") or ""
    return LETTER if proof and (row.get("account_key") or not proof.startswith("issuer:v1:")) else RECEIPT


def live(row: Row) -> bool:
    """Деньги владельца, которые уже двинулись: только такие строки бывают парой."""
    return (row.get("origin") in (None, "ledger", "statement") and row.get("kind") in (*IN, *OUT, *(() if row.get("origin") == "statement" else ("transfer",))) and bool(moved_on(row))
            and row.get("status") in (None, "bank") and not row.get("archived") and not row.get("reopened") and not row.get("copy")
            and not row.get("outside_owner") and not ledger.foreign(row))


def days_apart(one: Row, two: Row) -> int:
    return (date.fromisoformat(moved_on(two)) - date.fromisoformat(moved_on(one))).days


def account_ref(row: Row) -> str:
    """Счёт записи: отпечаток из письма банка или счёт выписки, их переименование не меняет. Нет ни того ни другого — название."""
    if stable := row.get("account_key") or row.get("origin") == "statement" and row.get("account_id"):
        return ID + stable
    return "name:" + (row.get("account") or "").strip().casefold()


def facts(row: Row) -> list[str]:
    """Что подтверждали. Изменилось — прежний ответ не действует."""
    return ["in" if row["kind"] in IN else "out", format(Decimal(row["amount"]).normalize(), "f"), row["currency"], moved_on(row),
            row.get("account_ref") or account_ref(row)]


def equal(one: Row, two: Row) -> bool:
    return (facts(one)[:3] == facts(two)[:3] and abs(days_apart(one, two)) <= NEAR
            and ("transfer" not in (one["kind"], two["kind"]) or same_account(one, two)))


def same_account(one: Row, two: Row) -> bool:
    refs = facts(one)[4], facts(two)[4]
    if all(r.startswith(ID) for r in refs):
        return refs[0] == refs[1]
    return bool(one.get("account")) and one["account"].strip().casefold() == (two.get("account") or "").strip().casefold()


def alike(one: Row, two: Row, *, review: bool = False) -> bool:
    """Один платёж по двум источникам: совпали направление, сумма, валюта и счёт. Чек своего счёта обычно не называет.
    Разный код операции или карта — это разные платежи."""
    differ = any(one.get(k) and two.get(k) and one[k].casefold() != two[k].casefold() for k in ("bank_code", "card"))
    missing = any(sort(row) == RECEIPT and not row.get("account") for row in (one, two))
    return (sort(one) != sort(two) and not differ and facts(one)[:3] == facts(two)[:3]
            and (review or not (one.get("conflict") or two.get("conflict")))
            and (same_account(one, two) or review and missing))


def proven_account(one: Row, two: Row) -> bool:
    """Один и тот же постоянный признак счёта у обеих записей. Одинаковое название этого не доказывает."""
    return (account := facts(one)[4]).startswith(ID) and account == facts(two)[4]


def exchanged(note: Row, charge: Row, days: fx_days.Days) -> bool:
    """Письмо в валюте покупки и списание в валюте того же счёта: курс дня письма, списание не раньше письма."""
    if (note["currency"] == charge["currency"] or facts(note)[0] != facts(charge)[0] or not same_account(note, charge)
            or not 0 <= days_apart(note, charge) <= NEAR):
        return False
    market = fx_days.rate(days, moved_on(note), note["currency"], charge["currency"])
    return market is not None and abs(Decimal(charge["amount"]) / Decimal(note["amount"]) / market - 1) <= SPREAD


def coded(note: Row, charge: Row) -> bool:
    """Тот же код операции банка. Код короткий и повторяется, поэтому сам по себе это только подсказка."""
    code = (note.get("bank_code") or "").casefold()
    return (bool(code) and code == (charge.get("bank_code") or "").casefold() and facts(note)[0] == facts(charge)[0]
            and 0 <= days_apart(note, charge) <= NEAR)


def order(row: Row) -> tuple:
    """Кто остаётся в суммах: перевод сильнее расхода, журнал полнее выписки, списание со счёта точнее письма о нём."""
    return row["kind"] != "transfer", sort(row) == STATEMENT, letter(row), not row.get("account"), moved_on(row), ref(row)


class Groups:
    """Строки, разложенные по покупкам. Пока решений нет, каждая строка сама по себе."""

    def __init__(self, operations: list[Row], given: Known) -> None:
        self.rows = {ref(row): row for row in operations if live(row)}
        for side, fields in given.evidence.items():
            if side in self.rows:
                self.rows[side].update(fields)
        self.links: list[Row] = []
        self.exact: set[str] = set()
        self.refused = {doc["id"] for doc in given.docs if doc["same"] is False}
        docs = sorted((doc for doc in given.docs if doc["same"] and not doc.get("agent_evidence")), key=lambda doc: (doc["at"], doc["id"]))
        for side, seen in (item for doc in docs for item in doc["seen"].items()):
            if side.startswith("statement:") and side not in self.rows:  # журнал читают и без выписок, а связь через них есть
                self.rows[side] = {"id": side, "origin": "statement", "kind": "income" if seen[0] == "in" else "expense",
                                   "amount": seen[1], "currency": seen[2], "day": seen[3], "account_ref": seen[4], "stub": True}
        self.of = {side: [row] for side, row in self.rows.items()}
        for doc in docs:
            if all(side in self.rows and facts(self.rows[side]) == seen for side, seen in doc["seen"].items()):
                self._join(*doc["pair"], doc["by"], doc["basis"])
        for one, two in merchant_payment.pairs(self.rows.values()):
            a, b = ref(one), ref(two)
            if self.automatic(a, b):
                self._join(a, b, BANK, "Совпали номер продавца, карта и исходная сумма")
            if self.of[a] is self.of[b]:
                self.exact.update(ref(row) for row in self.of[a])
        for one, two in self._by_code(given.days):
            if self.automatic(ref(one), ref(two)):
                self._join(ref(one), ref(two), BANK, "Совпали карта, код операции банка и сумма")
        self._join_same_day(given.active_day)

    def _near(self, side: Row, pool: list[Row]) -> list[Row]:
        """Покупки, с которыми можно связать покупку этой строки: по одной строке от каждой."""
        if ref(side) in self.exact:
            return []
        return list({id(self.of[ref(two)]): two for one in self.of[ref(side)] for two in pool
                     if ref(two) not in self.exact and alike(one, two) and self.automatic(ref(one), ref(two))}.values())

    def _join_same_day(self, active_day: str) -> None:
        """Письмо, чек и списание одного дня связываются сами, если вариант с обеих сторон один. Несколько — решает владелец."""
        days: dict[tuple, list[Row]] = defaultdict(list)
        for row in self.rows.values():
            if not row.get("stub") and moved_on(row) >= active_day:
                days[tuple(facts(row)[:4])].append(row)
        others = {LETTER, CHARGE, STATEMENT}
        for left, right in ((LETTER, {CHARGE}), (LETTER, {STATEMENT}), (CHARGE, {STATEMENT}), (RECEIPT, others)):
            for rows in days.values():
                ones = [r for r in rows if sort(r) == left and not (r.get("statement_verified") and right == {STATEMENT})]
                twos = [r for r in rows if sort(r) in right]
                for one in ones:
                    found = self._near(one, twos)
                    if len(found) == 1 and len(self._near(found[0], ones)) == 1:
                        self._join(ref(one), ref(found[0]), BANK, "Совпали сумма, валюта, счёт и день")

    def _by_code(self, days: fx_days.Days) -> list[tuple[Row, Row]]:
        codes: dict[str, tuple[list[Row], list[Row]]] = defaultdict(lambda: ([], []))
        for row in self.rows.values():
            if row.get("bank_code"):
                codes[row["bank_code"].casefold()][not letter(row)].append(row)
        return [(a, b) for letters, charges in codes.values() if len(letters) == len(charges) == 1 for a, b in [(letters[0], charges[0])]
                if a.get("card") and a["card"] == b.get("card") and proven_account(a, b) and coded(a, b)
                and (equal(a, b) or exchanged(a, b, days))]

    def joinable(self, one: str, two: str) -> bool:
        mine, theirs = self.of[one], self.of[two]
        sorts = [s for s in map(sort, [*mine, *theirs]) if s != RECEIPT]
        accounts = {account for row in (*mine, *theirs) if (account := facts(row)[4]).startswith(ID)}
        return (mine is not theirs and len(sorts) == len(set(sorts)) and len(accounts) < 2 and facts(mine[0])[0] == facts(theirs[0])[0]
                and not any(key(ref(a), ref(b)) in self.refused for a in mine for b in theirs))

    def automatic(self, one: str, two: str) -> bool:
        return self.joinable(one, two) and not any(merchant_payment.conflicts(a, b)
                                                   for a in self.of[one] for b in self.of[two])

    def _join(self, one: str, two: str, by: str, basis: str) -> None:
        if self.joinable(one, two):
            whole = self.of[one] + self.of[two]
            for row in whole:
                self.of[ref(row)] = whole
            if one in self.exact or two in self.exact:
                self.exact.update(ref(row) for row in whole)
            self.links.append({"one": one, "two": two, "by": by, "basis": basis})

    def linked(self, one: str, two: str) -> Row | None:
        return next((link for link in self.links if {link["one"], link["two"]} == {one, two}), None)

    def main(self, side: str) -> Row:
        """Строка покупки, которая остаётся в суммах."""
        return min(self.of[side], key=order)

    def silent(self) -> frozenset[str]:
        return frozenset(side for side in self.rows if ref(self.main(side)) != side)


def uncounted(book: list[Row], given: Known) -> frozenset[str]:
    """Исполнения записей журнала (`ledger.ref`), чьи деньги уже считает другая строка той же покупки."""
    return Groups(ledger.posted(book, ledger.today().isoformat()), given).silent()


def attached_evidence(book: list[Row], candidates: list[Row], given: Known) -> dict[str, str]:
    saved = {row["id"]: {**row, **given.evidence.get(row["id"], {})} for row in book if live(row)}
    incoming = {row["id"]: row for row in candidates if (row.get("classification") in ("receipt", "refund")
                or row.get("classification") == "unverified" and row.get("merchant_side") == merchant_payment.BANK)
                and "other" not in (row.get("payer"), row.get("account_owner")) and row["id"] not in saved}
    refused = {doc["id"] for doc in given.docs if doc["same"] is False}
    matched = {}
    for one, two in merchant_payment.pairs([*saved.values(), *incoming.values()]):
        a, b = one["id"], two["id"]
        accounts = {account for row in (one, two) if (account := account_ref(row)).startswith(ID)}
        if len(accounts) < 2 and key(a, b) not in refused and (a in saved) != (b in saved):
            source, kept = (b, a) if a in saved else (a, b)
            if incoming[source]["classification"] != "unverified" or proven_account(one, two):
                matched[source] = kept
    return matched


async def for_evidence(book: list[Row], candidates: list[Row]) -> dict[str, str]:
    if not candidates:
        return {}
    docs = await st.rows(STORE)
    if not any(d.get("agent_evidence") and d.get("same") for d in docs) and not any(item.get("merchant_ref") for item in candidates):
        return {}
    evidence = await merchant_evidence.fields(book)
    enriched = [{**r, **evidence.get(r["id"], {})} for r in book]
    extra = await agent_pair_evidence.fields(docs, enriched, candidates)
    incoming = [{**r, **extra.get(r["id"], {})} for r in candidates]
    return attached_evidence(book, incoming, Known(docs, evidence={**evidence, **extra}))


def brief(row: Row) -> Row:
    return {"ref": ref(row), "title": row["title"], "day": moved_on(row), "amount": row["amount"], "currency": row["currency"],
            "account": row.get("account") or "", "source": row.get("account_source") or row.get("source") or ""}


def show(groups: Groups) -> None:
    """Дописывает связанным строкам, с чем они связаны, кем и почему."""
    quiet = groups.silent()
    for link in groups.links:
        for side, other in ((link["one"], link["two"]), (link["two"], link["one"])):
            row, two = groups.rows[side], groups.rows[other]
            row["ref"] = side
            pair = row.setdefault("pair", {"counted": side not in quiet, "links": []})
            if not two.get("stub"):
                pair["links"].append({**brief(two), "by": link["by"], "basis": link["basis"]})


def silent(row: Row) -> bool:
    """Эти деньги уже в сумме связанной строки."""
    return bool(row.get("copy")) or "pair" in row and not row["pair"]["counted"]


def rate_days(book: list[Row]) -> set[str]:
    """Дни писем, у чьего счёта есть списания в другой валюте: за них нужен курс."""
    rows = [r for r in book if live(r) and r.get("account")]
    spent = {(r["account"].casefold(), r["currency"]) for r in rows if not letter(r)}
    return {moved_on(r) for r in rows if letter(r) and any(name == r["account"].casefold() and code != r["currency"] for name, code in spent)}
