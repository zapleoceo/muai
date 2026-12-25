"""Решения о похожих строках: одна это покупка или разные. Проводки не меняются, решение можно снять."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.pult_bridge import ACTOR, VIA_MCP

from dashboard.console import actions
from dashboard.console.finance import bybit_setup, fx_days, overview, same_purchase
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/pairs", dependencies=[Depends(bybit_setup.settings)])
Ref = Annotated[str, Field(min_length=1, max_length=128)]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    one: Ref
    two: Ref
    same: bool | None = Field(description="true — одна покупка, false — разные, null — снять решение")
    basis: str = Field(default="", max_length=500, description="На чём основано решение. Агенту обязательно")


class Decisions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pairs: list[Decision] = Field(min_length=1)


async def _operations() -> list[dict]:
    return (await overview.read(limit=None))["items"]


def _suggested(operations: list[dict], days: fx_days.Days) -> list[dict]:
    rows, found = {same_purchase.ref(r): r for r in operations if r.get("twins")}, {}
    for ref, row in rows.items():
        for option in row["twins"]:
            two = rows[option["ref"]]
            keep, other = same_purchase.ordered(row, two)
            market = fx_days.rate(days, same_purchase.day_of(other), other["currency"], keep["currency"])
            found[same_purchase.key(ref, option["ref"])] = {
                "one": same_purchase.brief(other), "two": same_purchase.brief(keep), "days": same_purchase.days_apart(other, keep),
                "market_rate": str(round(market, 4)) if market and other["currency"] != keep["currency"] else None,
                "only": len(row["twins"]) == len(two["twins"]) == 1}
    return sorted(found.values(), key=lambda p: (p["one"]["day"], p["one"]["ref"], p["two"]["day"], p["two"]["ref"]))


@router.get("")
async def get_pairs() -> dict:
    """Похожие пары для сверки (`only` — вариант единственный), действующие связи и пары, признанные разными."""
    operations = await _operations()
    return {"suggested": _suggested(operations, await fx_days.load()),
            "linked": [{"counted": same_purchase.brief(r), "other": r["pair"]} for r in operations if "pair" in r and r["pair"]["counted"]],
            "different": [doc for doc in await st.rows(same_purchase.STORE) if doc["same"] is False]}


@router.post("", dependencies=[Depends(actions.require_same_origin)])
async def decide(change: Decisions) -> dict:
    """Записывает все решения или ни одного."""
    agent = VIA_MCP.get()
    if agent and any(not item.basis for item in change.pairs):
        raise HTTPException(422, "Укажите основание для каждой пары")
    at = {same_purchase.ref(r): r for r in await _operations() if same_purchase.live(r)}
    async with st.atomic():
        docs = {doc["id"]: doc for doc in await st.rows(same_purchase.STORE)}
        for item in change.pairs:
            if item.same and not (item.one != item.two and item.one in at and item.two in at
                                  and same_purchase.same_side(at[item.one], at[item.two])):
                raise HTTPException(409, "Одной из операций уже нет или они в разные стороны. Обновите страницу")
            key = same_purchase.key(item.one, item.two)
            old = docs.get(key, {})
            docs[key] = await st.edit(same_purchase.STORE, key, old.get("rev", 0), {
                "pair": sorted((item.one, item.two)), "same": item.same, "basis": item.basis or "Решение владельца",
                "by": f"agent:{ACTOR.get() or 'mcp'}" if agent else "owner",
                "was": [*old.get("was", []), *([{k: old[k] for k in ("same", "by", "basis", "at")}] if old else [])]})
        sides = [side for doc in docs.values() if doc["same"] and all(s in at for s in doc["pair"]) for side in doc["pair"]]
        if any(sides.count(side) > 1 for item in change.pairs if item.same for side in (item.one, item.two)):
            raise HTTPException(409, "Операция уже связана с другой. Сначала снимите прежнюю связь")
    return {"saved": len(change.pairs)}
