"""Инструменты Финансиста (T1 §17.3): обычные функции службы, модель вызывает их по описанию.

Модели отданы инструменты чтения и предложений. Записывающих денежные факты (оплата платежа плана,
связь с чеком, объяснение, обязательство) в этой поставке нет: всё это — предложения владельцу.
Личный контур проверяется в момент записи предложения, а не только при отборе.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.financier import (
    deps,
    deps_io,
    deps_ledger,
    deps_plan,
    suggestions,
)
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.forecast import compute as forecast_compute

PLAN_HORIZON = timedelta(days=45)


@dataclass(frozen=True)
class Ctx:
    refs: set[str]
    today: date


Handler = Callable[[Ctx, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: dict[str, str]
    handler: Handler


class OutOfScope(Exception):
    """Операция, платёж или событие вне личного контура или не кандидат для этой операции."""


def _dec(value: Any) -> Decimal | None:
    return None if value in (None, "") else Decimal(str(value))


async def _own_tx(c: Ctx, tx_id: Any) -> dict[str, Any]:
    found = await deps_ledger.transactions(c.refs, tx_id=int(tx_id), limit=1)
    if isinstance(found, Unavailable) or not found:
        raise OutOfScope
    return found[0]


async def _tx_search(c: Ctx, a: dict[str, Any]) -> Any:
    since = c.today - timedelta(days=int(a.get("days") or 30))
    return await deps_ledger.transactions(
        c.refs, since=datetime.combine(since, datetime.min.time()), amount=_dec(a.get("amount")),
        currency=a.get("currency"), counterparty=a.get("counterparty"), limit=int(a.get("limit") or 20))


async def _tx_get(c: Ctx, a: dict[str, Any]) -> Any:
    return await _own_tx(c, a["tx_id"])


async def _money_near(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _own_tx(c, a["tx_id"])
    return await deps.money_near(Decimal(str(tx["amount"])), tx.get("currency"), tx["at"], tx_id=tx["id"])


async def _ob_find(c: Ctx, a: dict[str, Any]) -> Any:
    found = await deps_plan.obligations(c.refs)
    needle = str(a.get("query") or "").lower()
    if isinstance(found, Unavailable) or not needle:
        return found
    return [o for o in found if needle in f"{o.get('title')} {o.get('terms')}".lower()]


async def _plan_open(c: Ctx, a: dict[str, Any]) -> Any:
    return await deps_plan.open_plan(c.refs, c.today - PLAN_HORIZON, c.today + PLAN_HORIZON)


async def _suggest_plan(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _own_tx(c, a["tx_id"])
    feed = await _plan_open(c, a)
    item = None if isinstance(feed, Unavailable) else next((i for i in feed if i["id"] == int(a["item_id"])), None)
    if item is None:
        raise OutOfScope
    return await suggestions.suggest("plan_paid", f"{tx['id']}:{item['id']}", {"title": item.get("title"),
                                     "why": str(a.get("why") or "")[:500]}, tx_id=tx["id"], target_id=item["id"],
                                     confidence=float(a.get("confidence") or 0.5))


async def _suggest_link(c: Ctx, a: dict[str, Any]) -> Any:
    candidates = await _money_near(c, a)
    event_id = int(a["event_id"])
    if isinstance(candidates, Unavailable) or event_id not in {e["event_id"] for e in candidates}:
        raise OutOfScope  # скрытое, занятое D3, отклонённое владельцем или с другой суммой
    return await suggestions.suggest("event_link", f"{a['tx_id']}:{event_id}", {"why": str(a.get("why") or "")[:500]},
                                     tx_id=int(a["tx_id"]), target_id=event_id, confidence=float(a.get("confidence") or 0.5))


async def _suggest_explanation(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _own_tx(c, a["tx_id"])
    if isinstance(await deps_plan.rule_explanation(tx), dict):
        return {"skipped": "уже объяснена правилом владельца или F5"}
    return await suggestions.suggest("explanation", str(tx["id"]), {"explanation": str(a["explanation"])[:2000]},
                                     tx_id=tx["id"], confidence=float(a.get("confidence") or 0.5))


async def _suggest_obligation(c: Ctx, a: dict[str, Any]) -> Any:
    fields = ("direction", "kind", "title", "currency", "total_amount", "terms", "schedule", "event_id", "excerpt")
    return await suggestions.suggest("obligation", str(a["origin_ref"]), {k: a[k] for k in fields if k in a},
                                     confidence=float(a.get("confidence") or 0.5))


async def _owner_ask(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _own_tx(c, a["tx_id"])
    return await suggestions.suggest("question", str(tx["id"]), {"question": str(a["question"])[:1000]},
                                     tx_id=tx["id"])


async def _unavailable(dep: str) -> Unavailable:
    return Unavailable(dep)


_WHY = {"why": "почему", "confidence": "0..1"}
TOOLS: tuple[Tool, ...] = (
    Tool("tx.search", "операции личного контура по сумме, валюте, контрагенту за N дней",
         {"amount": "число", "currency": "код", "counterparty": "подстрока", "days": "число", "limit": "число"},
         _tx_search),
    Tool("tx.get", "одна операция по id", {"tx_id": "число"}, _tx_get),
    Tool("balances.get", "последние остатки по счетам", {}, lambda c, a: deps_ledger.balances(c.refs)),
    Tool("fx.rate", "курс base→quote", {"base": "код", "quote": "код"},
         lambda c, a: deps_ledger.fx_rate(a["base"], a["quote"])),
    Tool("vera.money_near", "чеки-кандидаты к операции: та же сумма рядом по времени (V2)", {"tx_id": "число"},
         _money_near),
    Tool("vera.context_transaction", "переписка и чеки к операции (V1)",
         {"amount": "число", "currency": "код", "at": "ISO-время", "direction": "in|out"},
         lambda c, a: deps_io.vera_post("/context/transaction", {k: a[k] for k in ("amount", "currency", "at",
                                                                                   "direction") if a.get(k)})),
    Tool("vera.context_event", "контекст события: переписка до него, автор (V1)", {"event_id": "число"},
         lambda c, a: deps_io.vera_post("/context/event", {"event_id": int(a["event_id"]), "before": 8})),
    Tool("vera.entity", "кто это, связи, последние контакты", {"name": "строка"}, lambda c, a: _unavailable("H1")),
    Tool("obligation.find", "обязательства «Я должен» и «Мне должны»", {"query": "подстрока"}, _ob_find),
    Tool("plan.open", "открытые платежи плана ±45 дней", {}, _plan_open),
    Tool("forecast.compute", "прогноз по плану на 30/90 дней", {"days": "30|90"},
         lambda c, a: forecast_compute(c.refs, c.today, int(a.get("days") or 30))),
    Tool("suggest.plan_paid", "предложить владельцу: операция закрывает платёж плана",
         {"tx_id": "число", "item_id": "число", **_WHY}, _suggest_plan),
    Tool("suggest.link_event", "предложить владельцу: событие — чек этой операции",
         {"tx_id": "число", "event_id": "число", **_WHY}, _suggest_link),
    Tool("suggest.explanation", "предложить объяснение операции", {"tx_id": "число", "explanation": "строка",
                                                                   "confidence": "0..1"}, _suggest_explanation),
    Tool("suggest.obligation", "предложить новое обязательство из договорённости в переписке",
         {"origin_ref": "ключ против дублей", "direction": "i_owe|owed_to_me",
          "kind": "debt|subscription|salary|project|bill|compensation|other", "title": "строка", "currency": "код",
          "total_amount": "число", "terms": "словами", "schedule": "правило повторения", "event_id": "число",
          "excerpt": "выдержка-основание"}, _suggest_obligation),
    Tool("owner.ask", "вопрос владельцу, когда данных не хватает", {"tx_id": "число", "question": "строка"},
         _owner_ask),
)
BY_NAME = {t.name: t for t in TOOLS}


def catalog() -> list[dict[str, Any]]:
    return [{"name": t.name, "description": t.description, "params": t.params} for t in TOOLS]


def plain(value: Any) -> Any:
    if isinstance(value, Unavailable):
        return value.as_dict()
    return json.loads(json.dumps(value, default=str))


async def call(name: str, args: dict[str, Any], ctx: Ctx) -> Any:
    tool = BY_NAME.get(name)
    if tool is None:
        return {"error": "UnknownTool"}
    try:
        return plain(await tool.handler(ctx, args))
    except (KeyError, ValueError, TypeError, OutOfScope) as e:
        return {"error": type(e).__name__}
