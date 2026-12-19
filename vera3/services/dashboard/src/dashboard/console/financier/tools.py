"""Инструменты Финансиста (T1 §17.3): обычные функции службы, модель вызывает их по описанию.

Каждый инструмент — тонкая обёртка над адаптером из `deps*`. Нет зависимости — ответ
`{"available": false, "dep": …, "reason": "not available yet"}`, модель видит это прямо.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.financier import deps, deps_io, deps_ledger, deps_plan
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.forecast import compute as forecast_compute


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


def _dec(value: Any) -> Decimal | None:
    return None if value in (None, "") else Decimal(str(value))


def _at(value: Any) -> datetime:
    return datetime.fromisoformat(str(value)).replace(tzinfo=None)


async def _tx_search(c: Ctx, a: dict[str, Any]) -> Any:
    since = c.today - timedelta(days=int(a.get("days") or 30))
    return await deps_ledger.transactions(
        c.refs, since=datetime.combine(since, datetime.min.time()), amount=_dec(a.get("amount")),
        currency=a.get("currency"), counterparty=a.get("counterparty"), limit=int(a.get("limit") or 20))


async def _tx_get(c: Ctx, a: dict[str, Any]) -> Any:
    found = await deps_ledger.transactions(c.refs, tx_id=int(a["tx_id"]), limit=1)
    return found if isinstance(found, Unavailable) else (found[0] if found else None)


async def _context_tx(c: Ctx, a: dict[str, Any]) -> Any:
    payload = {k: a[k] for k in ("amount", "currency", "at", "direction", "counterparty_raw") if a.get(k)}
    return await deps_io.vera_post("/context/transaction", payload)


async def _money_near(c: Ctx, a: dict[str, Any]) -> Any:
    return await deps.money_near(Decimal(str(a["amount"])), a.get("currency"), _at(a["at"]),
                                 int(a.get("days") or 3))


async def _ob_find(c: Ctx, a: dict[str, Any]) -> Any:
    found = await deps_plan.obligations(c.refs)
    needle = str(a.get("query") or "").lower()
    if isinstance(found, Unavailable) or not needle:
        return found
    return [o for o in found if needle in f"{o.get('title')} {o.get('terms')}".lower()]


async def _ob_upsert(c: Ctx, a: dict[str, Any]) -> Any:
    fields = {k: a[k] for k in ("direction", "kind", "title", "currency", "terms", "schedule", "confidence",
                                "origin_ref") if a.get(k) is not None}
    for k in ("total_amount", "remaining_amount"):
        if a.get(k) is not None:
            fields[k] = _dec(a[k])
    event = a.get("event_id")
    return await deps_plan.upsert_obligation(fields, c.refs, int(event) if event else None, a.get("excerpt", ""))


async def _explain(c: Ctx, a: dict[str, Any]) -> Any:
    return await deps_plan.save_explanation(int(a["tx_id"]), "explained", a["explanation"],
                                            float(a.get("confidence") or 0.7))


async def _owner_ask(c: Ctx, a: dict[str, Any]) -> Any:
    return await deps_plan.save_explanation(int(a["tx_id"]), "needs_owner", a["question"], None)


async def _unavailable(dep: str) -> Unavailable:
    return Unavailable(dep)


TOOLS: tuple[Tool, ...] = (
    Tool("tx.search", "операции личного контура по сумме, валюте, контрагенту за N дней",
         {"amount": "число", "currency": "код", "counterparty": "подстрока", "days": "число", "limit": "число"},
         _tx_search),
    Tool("tx.get", "одна операция по id", {"tx_id": "число"}, _tx_get),
    Tool("balances.get", "последние остатки по счетам", {}, lambda c, a: deps_ledger.balances(c.refs)),
    Tool("fx.rate", "курс base→quote", {"base": "код", "quote": "код"},
         lambda c, a: deps_ledger.fx_rate(a["base"], a["quote"])),
    Tool("vera.money_near", "события с той же суммой рядом по времени (V2)",
         {"amount": "число", "currency": "код", "at": "ISO-время", "days": "число"}, _money_near),
    Tool("vera.context_transaction", "переписка и чеки к операции (V1)",
         {"amount": "число", "currency": "код", "at": "ISO-время", "direction": "in|out",
          "counterparty_raw": "строка"}, _context_tx),
    Tool("vera.context_event", "контекст события: переписка до него, автор (V1)", {"event_id": "число"},
         lambda c, a: deps_io.vera_post("/context/event", {"event_id": int(a["event_id"]), "before": 8})),
    Tool("vera.entity", "кто это, связи, последние контакты", {"name": "строка"},
         lambda c, a: _unavailable("H1")),
    Tool("obligation.find", "обязательства «Я должен» и «Мне должны»", {"query": "подстрока"}, _ob_find),
    Tool("obligation.upsert", "завести обязательство с условиями и основанием из переписки",
         {"direction": "i_owe|owed_to_me", "kind": "debt|subscription|salary|project|bill|compensation|other",
          "title": "строка", "currency": "код", "total_amount": "число", "terms": "словами",
          "schedule": "правило повторения", "origin_ref": "ключ против дублей", "event_id": "число",
          "excerpt": "выдержка-основание"}, _ob_upsert),
    Tool("plan.rebuild", "перестроить платежи по обязательству", {"obligation_id": "число"},
         lambda c, a: deps_plan.rebuild_plan(int(a["obligation_id"]), c.today)),
    Tool("plan.mark_paid", "закрыть платёж плана операцией", {"item_id": "число", "tx_id": "число", "amount": "число"},
         lambda c, a: deps_plan.mark_paid(int(a["item_id"]), int(a["tx_id"]), Decimal(str(a["amount"])))),
    Tool("tx.explain", "записать объяснение операции", {"tx_id": "число", "explanation": "строка",
                                                        "confidence": "0..1"}, _explain),
    Tool("tx.link_event", "связать операцию с событием", {"tx_id": "число", "event_id": "число", "kind": "строка"},
         lambda c, a: deps_ledger.link_event(int(a["tx_id"]), int(a["event_id"]), a.get("kind") or "message", 0.8)),
    Tool("forecast.compute", "прогноз по плану на 30/90 дней", {"days": "30|90"},
         lambda c, a: forecast_compute(c.refs, c.today, int(a.get("days") or 30))),
    Tool("inbox.close", "закрыть финансовое входящее с результатом", {"item_id": "число", "result": "строка"},
         lambda c, a: deps_io.inbox_close(int(a["item_id"]), a["result"])),
    Tool("inbox.note", "заметка к финансовому входящему", {"item_id": "число", "note": "строка"},
         lambda c, a: deps_io.inbox_close(int(a["item_id"]), a["note"], close=False)),
    Tool("owner.ask", "вопрос владельцу, когда данных не хватает; операция помечается «неизвестна»",
         {"tx_id": "число", "question": "строка"}, _owner_ask),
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
        return {"error": f"нет инструмента {name}"}
    try:
        return plain(await tool.handler(ctx, args))
    except (KeyError, ValueError, TypeError) as e:
        return {"error": f"аргументы: {type(e).__name__} {e}"}
