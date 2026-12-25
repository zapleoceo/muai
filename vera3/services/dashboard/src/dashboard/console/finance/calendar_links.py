"""Чем уже покрыта будущая операция. Покрыта — второй раз не показываем, сомнение — отдельно от итогов, молча не пропадает ничего."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import inspect
from vera_shared.db.engine import get_session
from vera_shared.finance import obligations

from dashboard.console.finance import ledger, purpose, recurring, scope
from dashboard.console.finance.recurring import Link, Move, Series

COVERED, UNCLEAR, FREE = "covered", "unclear", "free"
MEANS = {"salary": purpose.SALARY, "debt": purpose.DEBT, "compensation": purpose.REFUND}  # вид обязательства


def payer(name: str) -> str:
    """Кто платит, без слов о назначении; пусто, если назвали только его: «Зарплата»."""
    return recurring.key(purpose.rest(name))


@dataclass(frozen=True)
class Claim:
    """Долг, обязательство или план владельца, который мог бы закрываться этими операциями."""
    title: str
    currency: str
    direction: str  # "out" | "in"
    source: str  # та же ссылка стоит у операций, которые его закрывали
    purpose: str = purpose.UNSAID  # за что платят; пусто — не сказано
    role: str = ""  # "bill" — платёж по плану, "open" — «мне должны» и «я должен» из журнала

    def names(self, name: str) -> bool:
        said = set((payer(name) or recurring.key(name)).split())
        return bool(said) and said <= set(recurring.key(self.title).split())


async def stored() -> bool:
    async with get_session() as s:
        return await (await s.connection()).run_sync(
            lambda conn: {"fin_obligations", "fin_plan_items"} <= set(inspect(conn).get_table_names()))


async def paid_links() -> dict[int, Link]:
    """Операция → обязательство, платёж которого она закрыла."""
    found = await obligations.paid_txs(await scope.confirmed_refs()) if await stored() else {}
    return {tx: Link(f"owed:{ident}", live) for tx, (ident, live) in found.items()}


def of_record(row: dict) -> Claim:
    return Claim(row["title"], row["currency"], "in" if row["kind"] == "receivable" else "out", f"plan:{row['id']}",
                 purpose.of(row["title"]), "bill" if row["kind"] == "bill" else "open")


def of_obligation(row: dict, ident: int) -> Claim:
    return Claim(row["title"], row["currency"], "in" if row["direction"] == "owed_to_me" else "out", f"owed:{ident}",
                 MEANS.get(row["kind"]) or purpose.of(row["title"]), "bill" if row["kind"] in ("subscription", "bill") else "")


async def standing(rows: list[dict]) -> list[Claim]:
    """Незакрытые долги журнала и действующие обязательства, даже если на этот месяц у них ничего нет."""
    found = [of_record(r) for r in rows if r.get("kind") in ledger.DEBTS and not r.get("archived")
             and (r.get("repeat") == "monthly" or not r.get("settled"))
             and all((r.get(who) or "self") == "self" for who in ("payer", "account_owner"))]
    if await stored():
        found += [of_obligation(o, o["id"]) for o in await obligations.live_titles(await scope.confirmed_refs())]
    return found


def divided(moves: Iterable[Move]) -> set[tuple[str, str]]:
    """Имена, часть операций которых уже названа долгом или зарплатой: остальные без объяснения могут быть тем же."""
    return {(payer(m.name), m.direction) for m in moves if m.link or m.purpose in (purpose.DEBT, purpose.SALARY)}


def doubled(last: Move, others: Iterable[Move]) -> bool:
    """Запись журнала или письма о деньгах, которые от того же имени и за то же приходят по выписке, пусть и в другой валюте."""
    who = set(payer(last.name).split())
    for other in others:
        theirs = set(payer(other.name).split())
        named = who <= theirs or theirs <= who if who and theirs else last.purpose == other.purpose == purpose.SALARY
        if named and other.direction == last.direction and (last.purpose == other.purpose or not last.purpose or not other.purpose):
            return True
    return False


def _by_plan(last: Move, plan: Claim) -> str:
    """Один план этого месяца с тем же именем против одного ряда. Разные назначения друг другу не мешают."""
    owed = plan.purpose == purpose.DEBT or plan.purpose == purpose.UNSAID and plan.role == "open"
    if last.purpose == purpose.DEBT and owed:
        return COVERED  # долг гасят и в другой валюте
    if last.purpose and plan.purpose:
        return FREE if last.purpose != plan.purpose else COVERED if plan.currency == last.currency else UNCLEAR
    exact = recurring.key(plan.title) == recurring.key(last.name) and plan.currency == last.currency
    return COVERED if not last.purpose and plan.role == "bill" and exact else UNCLEAR


def regular(series: Series, here: list[Claim], known: list[Claim], mixed: set[tuple[str, str]]) -> str:
    """`here` — запланированное на этот месяц, `known` — все незакрытые долги."""
    last, links = series.last, {m.link.source: m.link.live for m in series.moves if m.link}
    repaid = bool(links) if last.purpose in (purpose.DEBT, purpose.UNSAID) else not all(links.values())
    side = [c for c in here if c.direction == last.direction]
    verdicts = {_by_plan(last, c) for c in side if c.names(last.name)}
    if COVERED in verdicts or links.keys() & {c.source for c in side}:
        return COVERED
    if UNCLEAR in verdicts or repaid or series.mixed:
        return UNCLEAR
    debts = [c for c in known if c.direction == last.direction]
    if last.purpose == purpose.DEBT:
        return UNCLEAR if any(c.purpose in (purpose.DEBT, purpose.UNSAID) for c in debts) else FREE
    if last.purpose:
        return FREE
    rival = any(c.names(last.name) and (c.source.startswith("owed:") or c.currency != last.currency) for c in debts)
    return UNCLEAR if rival or (payer(last.name), last.direction) in mixed else FREE


def salary(last: Move, here: list[Claim], only: bool) -> str:
    """`only` — зарплата в этой валюте одна: тогда план «Зарплата» без имени относится к ней."""
    who, verdict = payer(last.name), FREE
    for plan in (c for c in here if c.direction == "in"):
        if last.link and plan.source == last.link.source:
            return COVERED
        theirs = payer(plan.title)
        if plan.purpose == purpose.SALARY and (theirs == who or not theirs or not who):
            if plan.currency == last.currency and (theirs == who or only):
                return COVERED
            verdict = UNCLEAR
        elif not plan.purpose and who and plan.names(who):
            verdict = UNCLEAR  # «Мне должны: ACME» — то ли зарплата, то ли долг
    return UNCLEAR if last.link and not last.link.live else verdict
