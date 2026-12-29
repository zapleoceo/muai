"""Решения владельца по операциям кафе и чеки, которые пока не удалось разобрать: один документ на подключение."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.finance import deposit_repo
from vera_shared.finance.deposit_repo import DIVIDEND, TOPUP
from vera_shared.pult_bridge import ACTOR, VIA_MCP

from dashboard.console.finance import ledger
from dashboard.console.finance.poster_owner import decided, fingerprint, key
from dashboard.console.studio_team import state as st

STORE = "finance_poster"
OWNER = "owner"
Span = tuple[date, date]


class Decision(BaseModel):
    """mine: true — моя операция, false — не моя, null — отменить решение. seen — отпечаток строки на экране."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=64)
    seen: str = Field(max_length=64)
    mine: bool | None = Field(description="true — операция владельца, false — не его, null — вернуть на проверку")
    basis: str = Field(default="", max_length=500, description="Где и когда владелец это подтвердил. Агенту обязательно")


async def load(scope: str) -> dict:
    return await st.find(STORE, scope) or {}


async def _save(scope: str, doc: dict, **fields: dict | list) -> None:
    await st.edit(STORE, scope, doc.get("rev", 0), {**doc, **fields})


async def find_row(scope: str, ident: str) -> dict:
    for row in await deposit_repo.entries("poster:" + scope):
        if f"deposit:{row['id']}" == ident and row["op"] in (TOPUP, DIVIDEND):
            return row
    raise HTTPException(404, "Операция не найдена. Обновите страницу")


async def decide(scope: str, change: Decision) -> dict:
    agent = VIA_MCP.get()
    if agent and not change.basis.strip():
        raise HTTPException(422, "Укажите, где и когда владелец подтвердил решение по этой операции")
    row = await find_row(scope, change.id)
    if change.seen != fingerprint(row):
        raise HTTPException(409, "Операция изменилась в Poster. Обновите страницу и проверьте её ещё раз")
    async with st.atomic():
        doc = await load(scope)
        decisions = dict(doc.get("decisions", {}))
        old = decisions.pop(key(row["op"], row["number"]), None)
        if change.mine is not None:
            decisions[key(row["op"], row["number"])] = {
                "mine": change.mine, "seen": change.seen, "comment": row["comment"], "at": st.clock(),
                "by": f"agent:{ACTOR.get() or 'mcp'}" if agent else OWNER, "basis": change.basis.strip()}
        repeated = old is None if change.mine is None else old and (old["mine"], old["seen"]) == (change.mine, change.seen)
        if not repeated:
            await _save(scope, doc, decisions=decisions)
    return await find_row(scope, change.id)  # пока решение сохранялось, чтение Poster могло изменить строку


def answer(row: Mapping, doc: Mapping) -> dict | None:
    """Действующее решение по строке. У прежних решений автора нет: тогда их принимал только владелец в Пульте."""
    if decided(row, doc.get("decisions", {})) is None:
        return None
    saved = doc["decisions"][key(row["op"], row["number"])]
    return {"mine": saved["mine"], "at": saved["at"], "by": saved.get("by", OWNER), "basis": saved.get("basis", "")}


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
