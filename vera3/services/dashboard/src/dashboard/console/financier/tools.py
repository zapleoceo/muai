"""Инструменты Финансиста (T1 §17.3): обычные функции службы, модель вызывает их по описанию.

Модель читает, предлагает, спрашивает и записывает вид операции сама (`tx.record`). Ответы уходят в запрос
Брокеру, поэтому события — только чеки, уже связанные с текущей операцией (`Ctx.tx_id`, связь D3 или владельца),
иначе `not_linked` без данных; кандидаты по сумме модели не отдаются.
Контур проверяется в момент записи.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from vera_shared.finance import explain_view, explain_write
from vera_shared.finance.explain_rules import identifies

from dashboard.console.financier import deps, deps_ledger, deps_plan, suggestions
from dashboard.console.financier.forecast import compute as forecast_compute
from dashboard.console.financier.minimal import (
    event_fields,
    obligation_fields,
    plan_fields,
    tx_fields,
)
from dashboard.console.studio_team import state as st

PLAN_HORIZON = timedelta(days=45)


@dataclass(frozen=True)
class Ctx:
    refs: set[str]
    today: date
    tx_id: int | None = None  # текущая операция разбора: события читаются только для неё
    reconciliation: dict[str, Any] | None = None
    similar: dict[str, Any] | None = None  # похожие операции, к которым относится тот же ответ
    writes: list[dict[str, Any]] | None = None  # движок: предложения копятся здесь и пишутся вместе с итогом


Handler = Callable[[Ctx, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: dict[str, str]
    handler: Handler


class OutOfScope(Exception):
    """Операция или платёж вне личного контура."""


class NotLinked(Exception):
    """Событие не связано с текущей операцией (или текущей операции нет): данных не отдаём."""


def _dec(value: Any) -> Decimal | None:
    return None if value in (None, "") else Decimal(str(value))


async def _own_tx(c: Ctx, tx_id: Any) -> dict[str, Any]:
    found = await deps_ledger.transactions(c.refs, tx_id=int(tx_id), limit=1)
    if not found:
        raise OutOfScope
    return found[0]


async def _current(c: Ctx) -> dict[str, Any]:
    if c.tx_id is None:
        raise NotLinked
    return await _own_tx(c, c.tx_id)


async def receipts(c: Ctx) -> list[dict[str, Any]]:
    """Чеки, уже связанные с текущей операцией (D3 или владелец). Кандидаты по сумме сюда не входят:
    совпадение суммы и времени не доказывает, что событие относится к этой операции."""
    tx = await _current(c)
    return [event_fields(e, True) for e in await deps.linked_receipts(tx["id"])]


async def _event(c: Ctx, a: dict[str, Any]) -> Any:
    found = next((e for e in await receipts(c) if e["event_id"] == int(a["event_id"])), None)
    if found is None:
        raise NotLinked
    return found


async def _tx_search(c: Ctx, a: dict[str, Any]) -> Any:
    since = c.today - timedelta(days=int(a.get("days") or 30))
    found = await deps_ledger.transactions(
        c.refs, since=datetime.combine(since, datetime.min.time()), amount=_dec(a.get("amount")),
        currency=a.get("currency"), counterparty=a.get("counterparty"), limit=int(a.get("limit") or 20))
    return [tx_fields(t) for t in found]


async def _tx_get(c: Ctx, a: dict[str, Any]) -> Any:
    return tx_fields(await _own_tx(c, a.get("tx_id", c.tx_id)))


async def _ob_find(c: Ctx, a: dict[str, Any]) -> Any:
    found = await deps_plan.obligations(c.refs)
    needle = str(a.get("query") or "").lower()
    return [obligation_fields(o) for o in found if not needle or needle in str(o.get("title") or "").lower()]


async def _plan_feed(c: Ctx) -> list[dict[str, Any]]:
    return await deps_plan.open_plan(c.refs, c.today - PLAN_HORIZON, c.today + PLAN_HORIZON)


async def _plan_open(c: Ctx, a: dict[str, Any]) -> Any:
    return [plan_fields(i) for i in await _plan_feed(c)]


async def _propose(c: Ctx, kind: str, key: str, payload: dict[str, Any], **fields: Any) -> Any:
    write = {"kind": kind, "key": key, "payload": payload, **fields}
    rival = {"question": "explanation", "explanation": "question"}.get(kind)
    if any(w["kind"] == rival for w in c.writes or ()) or await suggestions.spoken_for(kind, fields.get("tx_id")):
        return False
    if c.writes is None:
        return await (suggestions.ask_owner(fields["tx_id"], payload) if kind == "question" else suggestions.suggest(**write))
    free = await suggestions.available(**write)
    if free and kind != "question" and any((w["kind"], w["key"]) == (kind, key) for w in c.writes):
        return False
    if free:
        c.writes.append(plain(write))
    return free


async def _suggest_plan(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _current(c)
    item = next((i for i in await _plan_feed(c) if i["id"] == int(a["item_id"])), None)
    if item is None:
        raise OutOfScope
    return await _propose(c, "plan_paid", f"{tx['id']}:{item['id']}",
                          {"title": item.get("title"), "why": str(a.get("why") or "")},
                          tx_id=tx["id"], target_id=item["id"], confidence=float(a.get("confidence") or 0.5))


async def _suggest_explanation(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _current(c)
    if await deps_plan.rule_explanation(tx):
        return {"skipped": "уже объяснена правилом владельца или F5"}
    payload: dict[str, Any] = {"explanation": str(a["explanation"])}
    if c.similar and identifies(tx["counterparty_raw"]):  # иначе одно «нет» закрыло бы операции с разными людьми
        payload["similar"] = c.similar
    return await _propose(c, "explanation", str(tx["id"]), payload,
                          tx_id=tx["id"], confidence=float(a.get("confidence") or 0.5))


async def _suggest_obligation(c: Ctx, a: dict[str, Any]) -> Any:
    fields = ("direction", "kind", "title", "currency", "total_amount", "terms", "schedule")
    return await _propose(c, "obligation", str(a["origin_ref"]), {k: a[k] for k in fields if k in a},
                          tx_id=c.tx_id, confidence=float(a.get("confidence") or 0.5))


async def _owner_ask(c: Ctx, a: dict[str, Any]) -> Any:
    tx = await _current(c)
    question = str(a["question"]).strip()
    if not question:
        raise ValueError("empty question")
    payload: dict[str, Any] = {"question": question}
    if c.reconciliation:
        payload["vera_reconciliation"] = c.reconciliation
    if c.similar:
        payload["similar"] = c.similar
    return await _propose(c, "question", str(tx["id"]), payload, tx_id=tx["id"])


async def _record(c: Ctx, a: dict[str, Any]) -> Any:
    """Вид и категория записываются вместе с итогом разбора. При FINANCE_EXPLAIN=off записей нет: остаётся предложение."""
    tx = await _current(c)
    kind = str(a["kind"])
    words = explain_write.agent_text(kind, str(a.get("category") or ""), Decimal(str(tx["amount"])))
    if not explain_view.enabled():
        return await _propose(c, "explanation", str(tx["id"]), {"explanation": words, "source": "agent"},
                              tx_id=tx["id"], confidence=1.0)
    write = {"kind": RECORD, "tx_id": tx["id"], "payload": {"kind": kind, "explanation": words,
                                                             "remember": a.get("remember") is True}}
    if c.writes is None:
        return await record(write, c.refs)
    c.writes[:] = [w for w in c.writes if w["kind"] != RECORD] + [write]
    return True


async def record(write: dict[str, Any], refs: set[str]) -> bool:
    found = await deps_ledger.transactions(refs, tx_id=write["tx_id"], limit=1)
    said = write["payload"]
    if not found:
        return False
    async with st._use() as s:
        return await explain_write.write_agent(
            s, deps_plan.as_tx(found[0]), said["kind"], said["explanation"], refs, remember=said["remember"])


RECORD = "record"
_WHY = {"why": "почему", "confidence": "0..1"}
TOOLS: tuple[Tool, ...] = (
    Tool("tx.get", "операция по id (по умолчанию текущая): сумма, валюта, дата, счёт, контрагент",
         {"tx_id": "число"}, _tx_get),
    Tool("tx.search", "операции личного контура по сумме, валюте, контрагенту за N дней",
         {"amount": "число", "currency": "код", "counterparty": "подстрока", "days": "число", "limit": "число"},
         _tx_search),
    Tool("balances.get", "последние остатки по счетам", {}, lambda c, a: deps_ledger.balances(c.refs)),
    Tool("fx.rate", "курс base→quote", {"base": "код", "quote": "код"},
         lambda c, a: deps_ledger.fx_rate(a["base"], a["quote"])),
    Tool("vera.receipts", "чеки, уже связанные с текущей операцией (сумма, валюта, дата, источник)", {},
         lambda c, a: receipts(c)),
    Tool("vera.event", "один связанный чек текущей операции; иначе not_linked", {"event_id": "число"},
         _event),
    Tool("obligation.find", "обязательства «Я должен» и «Мне должны»", {"query": "подстрока названия"}, _ob_find),
    Tool("plan.open", "открытые платежи плана ±45 дней", {}, _plan_open),
    Tool("forecast.compute", "будущие платежи плана на 30/90 дней, просрочка отдельно, пробелы в суммах и курсах",
         {"days": "30|90"},
         lambda c, a: forecast_compute(c.refs, c.today, int(a.get("days") or 30))),
    Tool("tx.record", "записать вид и категорию текущей операции, когда они следуют из данных; владелец может отменить",
         {"kind": "expense|income|transfer (перевод между своими счетами)", "category": "короткая категория",
          "remember": "true — так же записывать следующие операции этого получателя"}, _record),
    Tool("suggest.plan_paid", "предложить владельцу: текущая операция закрывает платёж плана",
         {"item_id": "число", **_WHY}, _suggest_plan),
    Tool("suggest.explanation", "предложить объяснение текущей операции", {"explanation": "короткая фраза без номеров операций",
                                                                           "confidence": "0..1"},
         _suggest_explanation),
    Tool("suggest.obligation", "предложить новое обязательство",
         {"origin_ref": "ключ против дублей", "direction": "i_owe|owed_to_me",
          "kind": "debt|subscription|salary|project|bill|compensation|other", "title": "строка", "currency": "код",
          "total_amount": "число", "terms": "словами", "schedule": "правило повторения"}, _suggest_obligation),
    Tool("owner.ask", "вопрос владельцу о текущей операции", {"question": "строка"},
         _owner_ask),
)
BY_NAME = {t.name: t for t in TOOLS}


def catalog() -> list[dict[str, Any]]:
    return [{"name": t.name, "description": t.description, "params": t.params} for t in TOOLS]


def plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


async def call(name: str, args: dict[str, Any], ctx: Ctx) -> Any:
    tool = BY_NAME.get(name)
    if tool is None:
        return {"error": "UnknownTool"}
    try:
        return plain(await tool.handler(ctx, args))
    except NotLinked:
        return {"error": "not_linked"}
    except (KeyError, ValueError, TypeError, OutOfScope) as e:
        return {"error": type(e).__name__}
