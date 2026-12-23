"""Один открытый вопрос на группу операций без контрагента (`text_groups`). Модель не нужна, проводки не меняются.

Состав показанного владельцу не меняется: другой состав — это новая ревизия с новым номером (`…#2`), а прежняя строка
закрывается и остаётся в истории. Решение владельца касается только операций, названных в самой строке.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, update

from dashboard.console.financier import backlog_queue, flag, suggestions, text_scan
from dashboard.console.financier.deps import has_table
from dashboard.console.financier.journal import REVISION, named_in, naming
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.financier.text_groups import (
    amount_key,
    grouped,
    mark,
    names_payee,
    payee_key,
    question,
    without_merchant,
    wording,
)
from dashboard.console.studio_team import state as st

NEEDS = ("fin_transactions", "financier_seen", "financier_suggestions")
NEW_QUESTIONS = 5  # новых вопросов за проход, остальные задаст следующий
SIZE = 50  # операций в одном вопросе, остальные ждут решения по этим
ANSWERS = 200  # последних ответов владельца, которые можно предложить похожим операциям
Row = dict[str, Any]


@dataclass(frozen=True)
class Outcome:
    new: int  # вопросов о группах, у которых открытого не было
    place: Row  # откуда продолжит следующий проход


@dataclass(frozen=True)
class Want:
    kind: str
    base: str  # ключ без номера ревизии
    payload: Row


def base_of(row: Row) -> str:
    """Ключ без номера ревизии: у вопроса это группа, у предложения группа и ответ."""
    return row["key"].partition("#")[0]


async def settles(tx: Row) -> bool:
    """Модель не нужна: магазина нет вовсе или о таком получателе владельца уже спросили."""
    if not flag.backlog_enabled() or not wording(tx) or not await has_table("financier_suggestions"):
        return False
    if without_merchant(tx):
        return True
    t = suggestions_table.c
    async with st._use() as s:
        return (await s.execute(select(t.id).where(t.key.startswith(payee_key(tx))).limit(1))).first() is not None


async def _answers(refs: set[str], groups: Iterable[str]) -> dict[str, tuple[int, str]]:
    """Последний ответ владельца о получателе, названном в тексте банка."""
    given = await backlog_queue.unnamed(refs, limit=ANSWERS, answered=True)
    found = {tx["id"]: tx for tx in await backlog_queue.operations(refs, named=False, only=given)}
    last: dict[str, tuple[int, str]] = {}
    for tx in (found[ident] for ident in given if ident in found):
        if names_payee(tx) and tx["explanation"] and (group := payee_key(tx)) in groups:
            last.setdefault(group, (tx["id"], tx["explanation"]))
    return last


async def _declined(free: list[Row]) -> set[tuple[int, str]]:
    """Каким операциям владелец отказался дать предложенный ответ. Для новых операций получателя это не правило."""
    marks = {str(tx["id"]): mark(tx) for tx in free}
    return {(int(ident), base_of(row)) for row in await naming([tx["id"] for tx in free])
            if text_scan.mine(row) and (row["kind"], row["status"]) == ("explanation", "rejected")
            for ident, before in row["payload"]["marks"].items() if marks.get(ident) == before}


def _want(group: str, found: list[Row], answer: tuple[int, str] | None, mixed: bool) -> Want:
    marks = {str(tx["id"]): mark(tx) for tx in found}
    if answer:
        return Want("explanation", suggestions.answer_key(group, answer[1]), {
            "explanation": answer[1], "source": "owner_answer", "answered_tx_id": answer[0],
            "similar": backlog_queue.summary(found), "marks": marks})
    # `similar` означает, что ответ относится ко всем; иначе вопрос только перечисляет операции
    same = {"similar": backlog_queue.summary(found)} if names_payee(found[0]) else {"tx_ids": [tx["id"] for tx in found]}
    return Want("question", group, {"question": question(found, mixed=mixed),
                                    "source": "text_mixed" if mixed else "text_group", **same, "marks": marks})


async def _wanted(refs: set[str], view: text_scan.View) -> dict[str, Want]:
    """Что должно быть открыто по группам этого прохода, по порядку операций. Ключ — `base_of`."""
    free = [view.operations[ident] for ident in sorted(view.free)]
    known = await text_scan.known_groups({amount_key(tx) for tx in free if without_merchant(tx)})
    alike, mixed = grouped(free, known)
    answers = await _answers(refs, alike)
    declined = await _declined(free) if answers else set()
    shown = {base_of(row): named_in(row) for row in view.opened}
    wanted = {}
    for group, found in (alike | mixed).items():
        answer = answers.get(group)
        base = suggestions.answer_key(group, answer[1]) if answer else group
        offered = [tx for tx in found if answer and (tx["id"], base) not in declined]
        asked = [tx for tx in found if tx not in offered]
        for key, part, said in ((base, offered, answer), (group, asked, None)):
            if part:
                before = shown.get(key, set())
                ids = {tx["id"] for tx in sorted(part, key=lambda tx: (tx["id"] not in before, tx["id"]))[:SIZE]}
                wanted[key] = _want(group, [tx for tx in part if tx["id"] in ids], said, group in mixed)
    return dict(sorted(wanted.items(), key=lambda item: min(map(int, item[1].payload["marks"]))))


def _same(row: Row, want: Want) -> bool:
    return (row["kind"], base_of(row), row["payload"].get("marks")) == (want.kind, want.base, want.payload["marks"])


async def _next_key(s: Any, want: Want) -> str:
    t = suggestions_table.c
    before = await s.scalar(select(func.count()).select_from(suggestions_table).where(
        t.kind == want.kind, or_(t.key == want.base, t.key.startswith(f"{want.base}#"))))
    return f"{want.base}#{before + 1}" if before else want.base


async def _close(s: Any, row: Row, key: str | None, now: datetime, reason: str = "revision") -> bool:
    """Закрыть прежнюю ревизию. False: владелец успел решить сам, его решение не меняется."""
    t = suggestions_table.c
    closed = {"at": now.isoformat(), "reason": reason, "next": key}
    return bool((await s.execute(update(suggestions_table).where(t.id == row["id"], t.status == "open").values(
        status="rejected", decided_by=REVISION, decided_at=now, payload={**row["payload"], "closed": closed}))).rowcount)


async def _save(wanted: dict[str, Want], opened: list[Row], now: datetime) -> tuple[int, set[int]]:
    """Ответ: сколько вопросов новых и какие операции ждут следующего прохода."""
    new, left = 0, set[int]()
    rows: dict[str, list[Row]] = {}
    for row in opened:
        rows.setdefault(base_of(row), []).append(row)
    moved = {int(ident) for want in wanted.values() for ident in want.payload["marks"]}
    async with st._use() as s:
        for group in rows.keys() - wanted.keys():
            for row in rows[group]:
                await _close(s, row, None, now, "regrouped" if named_in(row) & moved else "settled")
        for group, want in wanted.items():
            before = rows.get(group, [])
            if any(_same(row, want) for row in before):
                continue
            if not before and want.kind == "question":
                if new == NEW_QUESTIONS:
                    left |= {int(ident) for ident in want.payload["marks"]}
                    continue
                new += 1
            key = await _next_key(s, want)
            if not all([await _close(s, row, key, now) for row in before]):
                continue  # состав решённого учтёт следующий проход
            await s.execute(suggestions._insert(s).values(
                kind=want.kind, key=key, payload=json.loads(json.dumps(want.payload, default=str)), status="open",
                created_at=now).on_conflict_do_nothing())
    return new, left


async def refresh(refs: set[str], version: str, now: datetime, saved: Row | None = None, *,
                  touched: Iterable[int] = (), paired: Iterable[int] = ()) -> Outcome:
    """Привести вопросы к нынешним операциям. `saved` — место прошлого прохода, `touched` — только что разобранные,
    `paired` ждут разбора пары. Источник недоступен: место прежнее.
    """
    saved = saved or {}
    if not refs or not all([await has_table(name) for name in NEEDS]):
        return Outcome(0, saved)
    view = await text_scan.read(refs, version, now, saved, touched, paired)
    new, left = await _save(await _wanted(refs, view), view.opened, now)
    # Группы сверх предела не пропускаются: следующий проход начнёт с первой из них.
    cursor = min(left & view.page) - 1 if left & view.page else view.cursor
    return Outcome(new, {"cursor": cursor, "recheck": view.recheck})
