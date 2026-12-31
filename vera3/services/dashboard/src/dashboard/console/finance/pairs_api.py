"""Решения о похожих строках: одна это покупка или разные. Проводки не меняются, решение можно снять."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.pult_bridge import ACTOR, VIA_MCP

from dashboard.console import actions
from dashboard.console.finance import (
    bybit_setup,
    fx_days,
    ledger,
    overview,
    same_purchase,
    statement_twins,
)
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/pairs", dependencies=[Depends(bybit_setup.settings)])
OWNER = "owner"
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


def _offer(extra: dict, keep: dict, only: bool, days: fx_days.Days) -> dict:
    market = fx_days.rate(days, ledger.moved_on(extra), extra["currency"], keep["currency"])
    return {"one": same_purchase.brief(extra), "two": same_purchase.brief(keep), "days": same_purchase.days_apart(extra, keep),
            "market_rate": str(round(market, 4)) if market and extra["currency"] != keep["currency"] else None, "only": only}


@router.get("")
async def get_pairs() -> dict:
    """Похожие пары для сверки (`only` — вариант единственный), действующие связи и пары, признанные разными."""
    given = await same_purchase.known()
    operations = (await overview.read(limit=None))["items"]
    groups = same_purchase.Groups(operations, given)
    links = {same_purchase.key(link["one"], link["two"]): {
        **link, "counted": same_purchase.ref(groups.main(link["one"]))} for link in groups.links}
    for row in operations:
        for link in row.get("pair", {}).get("links", []):
            one, two = same_purchase.ref(row), link["ref"]
            links.setdefault(same_purchase.key(one, two), {
                "one": one, "two": two, "by": link["by"], "basis": link["basis"], "counted": one})
    offers = [_offer(*pair, given.days) for pair in statement_twins.suggested(groups, given.days).values()]
    return {"suggested": sorted(offers, key=lambda p: (p["one"]["day"], p["one"]["ref"], p["two"]["day"], p["two"]["ref"])),
            "linked": list(links.values()),
            "different": [doc for doc in given.docs if doc["same"] is False]}


def _check(item: Decision, old: dict, groups: same_purchase.Groups, days: fx_days.Days, agent: bool) -> bool:
    """Нужна ли запись. Связать или развести можно только пару, которую предложил подбор, а агенту — только единственный вариант."""
    link = groups.linked(item.one, item.two)
    said = old.get("same")
    repeated = item.same == said and (link is not None or not said)
    if agent and said is not None and old["by"] == OWNER and not repeated:
        raise HTTPException(409, "На эту пару ответил владелец, агент его ответ не меняет")
    if repeated:
        return False
    if item.same is None or item.same is False and (said or link):
        return True
    if item.one in groups.of and item.two in groups.of:
        mains = (same_purchase.ref(groups.main(side)) for side in (item.one, item.two))
        if offer := statement_twins.suggested(groups, days).get(same_purchase.key(*mains)):
            if agent and not offer[2]:
                raise HTTPException(409, "У этих операций есть другие варианты или они разного вида, решает владелец в Пульте")
            return True
    raise HTTPException(409, "Эти операции не предложены как одна покупка: их нет, они уже связаны или не похожи. Обновите страницу")


@router.post("", dependencies=[Depends(actions.require_same_origin)])
async def decide(change: Decisions) -> dict:
    """Записывает все решения или ни одного. Каждая следующая пара сверяется уже с учётом предыдущих."""
    agent = VIA_MCP.get()
    if agent and any(not item.basis for item in change.pairs):
        raise HTTPException(422, "Укажите основание для каждой пары")
    saved = 0
    async with st.atomic():
        operations = (await overview.read(limit=None))["items"]
        given = await same_purchase.known()
        docs = {doc["id"]: doc for doc in given.docs}
        for item in change.pairs:
            groups = same_purchase.Groups(operations, same_purchase.Known(list(docs.values()), given.days, given.active_day))
            key = same_purchase.key(item.one, item.two)
            old = docs.get(key, {})
            if not _check(item, old, groups, given.days, agent):
                continue
            docs[key] = await st.edit(same_purchase.STORE, key, old.get("rev", 0), {
                "pair": sorted((item.one, item.two)), "same": item.same, "basis": item.basis or "Решение владельца",
                "seen": {side: same_purchase.facts(groups.rows[side]) for side in (item.one, item.two) if side in groups.rows},
                "by": f"agent:{ACTOR.get() or 'mcp'}" if agent else OWNER,
                "was": [*old.get("was", []), *([{k: old[k] for k in ("same", "by", "basis", "at", "seen")}] if old else [])]})
            saved += 1
    return {"saved": saved}
