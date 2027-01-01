"""Решения владельца по операциям кафе и чеки, которые пока не удалось разобрать: один документ на подключение."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.finance import deposit_repo
from vera_shared.finance.deposit_repo import CHARGED, DIVIDEND, TOPUP
from vera_shared.pult_bridge import ACTOR, VIA_MCP

from dashboard.console.finance import ledger
from dashboard.console.finance.poster_owner import decided, fingerprint, key
from dashboard.console.studio_team import state as st

STORE = "finance_poster"
OWNER = "owner"
Span = tuple[date, date]


class Decision(BaseModel):
    """mine: true — моя операция, false — не моя, null — отменить решение. seen — значение из последнего чтения."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=64)
    seen: str = Field(max_length=129)
    purpose: Literal["own_transfer", "external_reimbursement", "dividend"] = Field(
        default="own_transfer", description="own_transfer — свои деньги; external_reimbursement — внешнее возмещение; dividend — подтверждение назначения выплаты только для прогноза")
    mine: bool | None = Field(description="true — операция владельца, false — не его, null — вернуть на проверку")


async def load(scope: str) -> dict:
    return await st.find(STORE, scope) or {}


async def _save(scope: str, doc: dict, **fields: dict | list) -> None:
    await st.edit(STORE, scope, doc.get("rev", 0), {**doc, **fields})


async def find_row(scope: str, ident: str) -> dict:
    for row in await deposit_repo.entries("poster:" + scope):
        if f"deposit:{row['id']}" == ident and row["op"] in (TOPUP, DIVIDEND):
            return row
    raise HTTPException(404, "Операция не найдена. Обновите страницу")


def token(row: Mapping, doc: Mapping) -> str:
    """Что прочитано перед решением. Агенту — ещё состояние источника и счёт записей: чужой ответ он не затрёт."""
    if not VIA_MCP.get():
        return fingerprint(row)
    return f"{fingerprint(row)}:{row['state']}:{doc.get('turns', {}).get(key(row['op'], row['number']), 0)}"


async def decide(scope: str, change: Decision) -> dict:
    found = await find_row(scope, change.id)
    async with st.atomic(), st._use() as session:
        doc = await load(scope)
        row = await deposit_repo.locked(session, found["id"])  # до записи решения чтение Poster эту строку не изменит
        source, name = fingerprint(row), key(row["op"], row["number"])
        if change.seen.partition(":")[0] != source or VIA_MCP.get() and row["state"] != CHARGED:
            raise HTTPException(409, "Операция изменилась в Poster. Обновите страницу и проверьте её ещё раз")
        if change.purpose == "external_reimbursement" and (
                change.mine is not True or row["op"] != TOPUP
                or row["state"] != CHARGED or Decimal(str(row["amount"])) <= 0):
            raise HTTPException(422, "Внешнее возмещение доступно только для подтверждённого прихода на свой депозит")
        if change.purpose == "dividend" and (change.mine is not True or row["op"] != DIVIDEND
                or row["state"] != CHARGED or Decimal(str(row["amount"])) <= 0):
            raise HTTPException(422, "Назначение дивидендов подтверждается только для своей действующей положительной выплаты")
        decisions = dict(doc.get("decisions", {}))
        old = decisions.pop(name, None)
        repeated = old is None if change.mine is None else old and (old["mine"], old["seen"], old.get("purpose", "own_transfer")) == (change.mine, source, change.purpose)
        if not repeated and change.seen != token(row, doc):
            raise HTTPException(409, "По операции уже есть другое решение. Прочитайте её ещё раз")
        if change.mine is not None:
            decisions[name] = {
                "mine": change.mine, "purpose": change.purpose, "seen": source, "comment": row["comment"], "at": st.clock(),
                "by": f"agent:{ACTOR.get() or 'mcp'}" if VIA_MCP.get() else OWNER}
        if not repeated:
            turns = doc.get("turns", {})
            await _save(scope, doc, decisions=decisions, turns={**turns, name: turns.get(name, 0) + 1})
    return await find_row(scope, change.id)  # пока решение сохранялось, чтение Poster могло изменить строку


def answer(row: Mapping, doc: Mapping) -> dict | None:
    """Действующее решение по строке. У прежних решений автора нет: тогда их принимал только владелец в Пульте."""
    if decided(row, doc.get("decisions", {})) is None:
        return None
    saved = doc["decisions"][key(row["op"], row["number"])]
    return {"mine": saved["mine"], "at": saved["at"], "by": saved.get("by", OWNER),
            "purpose": saved.get("purpose", "own_transfer")}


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
