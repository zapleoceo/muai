"""Чем уже покрыта будущая операция: связь с обязательством из данных, а по одному имени — только сомнение."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import inspect
from vera_shared.db.engine import get_session
from vera_shared.finance import obligations

from dashboard.console.finance import ledger, purpose, recurring, scope
from dashboard.console.finance.recurring import Move

COVERED, UNCLEAR, FREE = "covered", "unclear", "free"


@dataclass(frozen=True)
class Claim:
    """Долг, обязательство или план владельца, который мог бы закрываться этими операциями."""
    title: str
    currency: str
    direction: str  # "out" | "in"
    standing: bool = False  # обязательство: живёт, пока его не закрыли, и мешает прогнозу в любой валюте
    pays: bool = True  # может быть планом зарплаты; долг им быть не может

    def names(self, name: str) -> bool:
        said = set(recurring.key(name).split())
        return bool(said) and said <= set(recurring.key(self.title).split())


async def stored() -> bool:
    async with get_session() as s:
        return await (await s.connection()).run_sync(
            lambda conn: {"fin_obligations", "fin_plan_items"} <= set(inspect(conn).get_table_names()))


async def paid_tx_ids() -> set[int]:
    """Операции, которыми закрыты платежи обязательств."""
    return await obligations.paid_tx_ids(await scope.confirmed_refs()) if await stored() else set()


async def claims(rows: list[dict]) -> list[Claim]:
    """Незакрытые долги журнала и действующие обязательства."""
    found = [Claim(r["title"], r["currency"], "in" if r["kind"] == "receivable" else "out", pays=False)
             for r in rows if r.get("kind") in ledger.DEBTS and not r.get("archived")
             and (r.get("repeat") == "monthly" or not r.get("settled"))
             and all((r.get(who) or "self") == "self" for who in ("payer", "account_owner"))]
    if await stored():
        found += [Claim(o["title"], o["currency"], "in" if o["direction"] == "owed_to_me" else "out", True, o["kind"] == "salary")
                  for o in await obligations.live_titles(await scope.confirmed_refs())]
    return found


def planned(entries: Iterable[dict]) -> list[Claim]:
    """То, что уже стоит в месяце: свои планы и платежи обязательств."""
    return [Claim(e["title"], e["currency"], e["direction"], pays=e["pays"]) for e in entries]


def divided(moves: list[Move]) -> set[tuple[str, str]]:
    """Имена, часть операций которых уже названа долгом или зарплатой: остальные без объяснения могут быть тем же."""
    return {(recurring.key(m.name), m.direction) for m in moves if m.linked or m.purpose in (purpose.DEBT, purpose.SALARY)}


def standing(last: Move, known: list[Claim], mixed: set[tuple[str, str]]) -> str:
    """Имя вместе с назначением «долг» — связь. Одно имя — сомнение, такой ряд в итоги не входит."""
    near = [c for c in known if c.direction == last.direction]
    named = [c for c in near if c.names(last.name)]
    if last.purpose == purpose.DEBT:
        return COVERED if named else UNCLEAR if any(not c.pays for c in near) else FREE
    if last.purpose != purpose.UNSAID:
        return FREE
    rival = any(c.standing or c.currency != last.currency for c in named)
    return UNCLEAR if rival or (recurring.key(last.name), last.direction) in mixed else FREE
