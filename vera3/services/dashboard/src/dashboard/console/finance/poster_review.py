"""Решения владельца по операциям кафе и чеки, которые пока не удалось разобрать: один документ на подключение."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, date
from decimal import Decimal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.finance import deposit_repo
from vera_shared.finance.deposit_repo import DIVIDEND, OP_TYPE, ORDER, TOPUP

from dashboard.console.finance import ledger
from dashboard.console.studio_team import state as st

STORE = "finance_poster"
Span = tuple[date, date]


class Decision(BaseModel):
    """mine: true — моя операция, false — не моя, null — вернуть на проверку. seen — отпечаток строки на экране."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=64)
    seen: str = Field(max_length=64)
    mine: bool | None


async def load(scope: str) -> dict:
    return await st.find(STORE, scope) or {}


async def _save(scope: str, doc: dict, **fields: dict | list) -> None:
    await st.edit(STORE, scope, doc.get("rev", 0), {**doc, **fields})


def key(op: str, number: str) -> str:
    return f"{op}:{number}"


def fingerprint(row: dict) -> str:
    """Что именно видел владелец: операция, категория, хеш комментария, сумма, время и способ оплаты."""
    facts = (row["op"], row["number"], row["category"], row["comment"], format(Decimal(str(row["amount"])), ".2f"),
             row["at"].astimezone(UTC).isoformat(), row["method"])
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


def decided(row: dict, decisions: Mapping[str, dict]) -> bool | None:
    """Решение владельца, пока строка та же, что он видел."""
    decision = decisions.get(key(row["op"], row["number"]))
    return decision["mine"] if decision and decision["seen"] == fingerprint(row) else None


def is_mine(row: dict, decisions: Mapping[str, dict]) -> bool | None:
    """Чеки Poster отдаёт по id клиента. Операцию кафе своей делает только решение владельца."""
    return True if row["op"] in (OP_TYPE, ORDER) else decided(row, decisions)


async def _row(scope: str, ident: str) -> dict:
    for row in await deposit_repo.entries("poster:" + scope):
        if f"deposit:{row['id']}" == ident and row["op"] in (TOPUP, DIVIDEND):
            return row
    raise HTTPException(404, "Операция не найдена. Обновите страницу")


async def decide(scope: str, change: Decision) -> dict:
    row = await _row(scope, change.id)
    if change.seen != fingerprint(row):
        raise HTTPException(409, "Операция изменилась в Poster. Обновите страницу и проверьте её ещё раз")
    async with st.atomic():
        doc = await load(scope)
        decisions = {k: v for k, v in doc.get("decisions", {}).items() if k != key(row["op"], row["number"])}
        if change.mine is not None:
            decisions[key(row["op"], row["number"])] = {"mine": change.mine, "seen": change.seen, "at": st.clock()}
        await _save(scope, doc, decisions=decisions)
    return await _row(scope, change.id)  # пока решение сохранялось, чтение Poster могло изменить строку


async def remember(scope: str, skipped: Mapping[str, Span], clear: Iterable[str] = (), asked: Iterable[str] = ()) -> int:
    """Обновляет список неразобранных чеков и возвращает его длину. asked — их только что запросили снова."""
    today, asked, clear = ledger.today().isoformat(), set(asked), set(clear)
    async with st.atomic():
        doc = await load(scope)
        old = doc.get("pending", {})
        new = {n: {**p, "tried": today} if n in asked else p for n, p in old.items() if n not in clear}
        new |= {n: {"from": a.isoformat(), "to": b.isoformat(), "tried": today} for n, (a, b) in skipped.items()}
        if new != old:
            await _save(scope, doc, pending=new)
    return len(new)


async def unclear_flow(scope: str, found: set[str], seen: set[str], *, afresh: bool) -> int:
    """Неразобранные операции кафе копятся за все окна; чтение истории с начала считает их заново."""
    async with st.atomic():
        doc = await load(scope)
        old = doc.get("unclear", [])
        new = sorted((set() if afresh else set(old) - seen) | found)
        if new != old:
            await _save(scope, doc, unclear=new)
    return len(new)


def due(doc: dict, limit: int) -> dict[Span, list[str]]:
    """Дни неразобранных чеков, которые сегодня ещё не запрашивали: не больше limit, давние попытки первыми."""
    today, spans = ledger.today().isoformat(), {}
    for number, p in sorted(doc.get("pending", {}).items(), key=lambda item: item[1]["tried"]):
        if p["tried"] < today:
            spans.setdefault((date.fromisoformat(p["from"]), date.fromisoformat(p["to"])), []).append(number)
    return dict(list(spans.items())[:limit])
