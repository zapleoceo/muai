"""A single read-only navigation step for an already answered financial handoff.

The event and policy establish scope, not the model's arguments. An existing
record is not proof that it belongs to this event. Never post or link money here.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from vera_shared.inbox.clarification import read_answer
from vera_shared.inbox.policy import Policy
from vera_shared.llm.redact_boundary import masked_json
from vera_shared.redact_view import redact_view

from dashboard.console.financier import deps_ledger, deps_plan, legacy_evidence
from dashboard.console.financier.minimal import obligation_fields, tx_fields
from dashboard.console.financier.suggestions import fingerprint
from dashboard.console.financier.tools import Ctx

log = logging.getLogger(__name__)
VERSION = "event-evidence-v2"
_PREVIOUS_VERSION = "event-evidence-v1"
GUIDE = (
    "Прежде чем снова оставить событие на уточнение, найди имеющееся доказательство. "
    'Выбери один маршрут JSON {"tool":"obligation.find","args":{"query":"слова ответа"}} '
    'или {"tool":"tx.search","args":{"counterparty":"имя из ответа","amount":"сумма","currency":"код","day":"YYYY-MM-DD"}} '
    'или {"tool":"tx.get","args":{}} для уже связанной операции; '
    'или {"tool":"tx.search_fact","args":{"fact":"ключ из evidence_facts","counterparty":"имя из ответа"}}. '
    'Для типизированного факта сервер сам подставит дату события, сумму и валюту; дата события не доказывает дату оплаты. '
    'Если показана possible_transaction, можно выбрать {"tool":"tx.candidate","args":{}}: только кандидат. '
    'Для уже погашенного старого долга выбери {"tool":"legacy.find","args":{"fact":"ключ из legacy_answer_facts"}}. '
    'Сервер сверит исходную сумму/валюту, полное имя из банковского источника и существующую дату погашения; только кандидат. '
    'Обычный tx.search допустим лишь при буквальном ISO-дне, сумме и валюте в ответе. '
    'если подходящего маршрута нет, {"tool":null}. Не придумывай реквизиты.'
)
FINAL = (
    "Это единственное чтение. Сопоставь доказательство с событием. Только confirmed — однозначная существующая связь. "
    'Верни decision и reason, а для include/exclude также evidence (точный ключ confirmed). '
    "Кандидат, неоднозначность, отказ доступа или недостающий факт — clarify, не повторяй прежний вопрос. "
    "Никаких действий с деньгами."
)
MISSING = "Нет однозначного подтверждения по доступным источникам"


def input_key(row: dict, policy: Policy) -> str:
    if row.get("legacy_answer_facts"):
        return fingerprint(VERSION, row["revision"], policy.receipt, row["legacy_answer_facts"], row.get("legacy_context"))
    return fingerprint(VERSION, row["revision"], policy.receipt)


def allowed(row: dict, policy: Policy) -> bool:
    # The existing local tools are the owner's personal contour, not a
    # restaurant ledger. A project classification cannot delegate a connector.
    return (row.get("project") == policy.project == "personal" and policy.agent == "finance"
            and policy.allowed and row.get("terminal_question") == "answered" and not row.get("route_pending"))


def pending(row: dict, policy: Policy, previous: dict) -> bool:
    if not (allowed(row, policy) and previous.get("decision") == "clarify"
            and previous.get("closed_question_reviewed") is True
            and previous.get("revision") == row["revision"] and previous.get("policy") == policy.receipt):
        return False
    prior = previous.get("evidence_pass") or {}
    if prior.get("input") == fingerprint(_PREVIOUS_VERSION, row["revision"], policy.receipt):
        # The new contract adds a source-grounded route, not a blanket repeat of
        # completed searches. A prior failure is eligible only with new usable navigation.
        return prior.get("status") in {"invalid", "unavailable"} and bool(facts(row) or row.get("operation") or row.get("legacy_answer_facts"))
    return prior.get("input") != input_key(row, policy)


def _literal(value: object, answer: str, *, minimum: int = 1) -> str | None:
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= 96:
        return None
    value = value.strip()
    if redact_view(value) != value or value.casefold() not in answer.casefold():
        return None
    return value


def _number(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and 0 < number < Decimal("1e20") and number.as_tuple().exponent >= -8 else None
    except (InvalidOperation, ValueError):
        return None


def facts(row: dict) -> list[dict]:
    """The existing event_money projection, not a new extraction of dates or amounts from text."""
    result = []
    for money in row.get("money", ()):
        if money.get("event_id") != row["event_id"] or money.get("origin") not in {"text", "attachment", "media"}:
            continue
        number, currency = _number(money.get("amount")), money.get("currency")
        at = money.get("occurred_at")
        if number is None or not isinstance(currency, str) or not (3 <= len(currency) <= 4 and currency.isascii() and currency.isalpha()):
            continue
        if not isinstance(at, (date, datetime)):
            continue
        day = at.date() if isinstance(at, datetime) else at
        key = fingerprint("event_money", row["event_id"], number, currency, money["origin"], at)
        result.append({"key": key, "source": "event_money", "event_id": row["event_id"],
                       "origin": money["origin"], "event_day": day.isoformat(),
                       "amount": str(number), "currency": currency.upper()})
    return result


async def _search(ctx: Ctx, party: str, amount: Decimal, currency: str, day: date, *,
                  source: str, provenance: dict | None = None) -> dict:
    found = await deps_ledger.transactions(ctx.refs, amount=amount, currency=currency,
                                           on_day=day, exact_counterparty=party, limit=2)
    # Even a unique date/amount/person match does not establish the link.
    result = _result(source, [tx_fields(item, receipt=False) for item in found])
    if provenance:
        result["provenance"] = provenance
    if len(found) == 1:
        result["rows"][0]["prior_receipt_exists"] = await deps_ledger.prior_receipt_exists(ctx.refs, found[0]["id"])
    return result


def _result(source: str, rows: list[dict], confirmed: str | None = None) -> dict:
    return {"source": source, "status": "confirmed" if confirmed else "ambiguous" if len(rows) > 1
            else "candidate" if rows else "not_found", "confirmed": confirmed, "rows": rows}


async def lookup(row: dict, policy: Policy, ctx: Ctx, choice: dict) -> dict:
    if not allowed(row, policy):
        return {"status": "denied"}
    said = await read_answer(row["event_id"])
    answer = redact_view(str(said.get("owner_answer") or ""))
    if not answer:
        return {"status": "unavailable"}
    route, args = choice.get("tool"), choice.get("args", {})
    if not isinstance(args, dict):
        return {"status": "invalid"}
    try:
        if route == "obligation.find" and set(args) == {"query"}:
            query = _literal(args["query"], answer, minimum=5)
            if query is None:
                return {"status": "invalid"}
            found = await deps_plan.evidence_obligations(ctx.refs, row["event_id"], query)
            linked = [item for item in found if item["linked"]]
            key = f"obligation:{linked[0]['id']}" if len(linked) == 1 and len(found) == 1 else None
            return _result(route, [{**obligation_fields(item), "event_link": bool(item["linked"])} for item in found], key)
        if route == "tx.get" and not args and row.get("tx_id") is not None:
            found = await deps_ledger.transactions(ctx.refs, tx_id=row["tx_id"], limit=1)
            return _result(route, [tx_fields(item, receipt=True) for item in found],
                           f"tx:{row['tx_id']}" if found else None)
        if route == "legacy.find" and set(args) == {"fact"}:
            # Re-derive the server-owned search token from the same scoped answered question.
            tokens = legacy_evidence.answer_facts(row["event_id"], answer, said.get("answer_agent"))
            source = next((m for m in tokens if m["key"] == args["fact"] and m in row.get("legacy_answer_facts", [])), None)
            if source is None:
                return {"status": "invalid"}
            result = await legacy_evidence.lookup(row.get("legacy_context"), source)
            refs = [{k: item[k] for k in ("id", "source_event", "settled_on", "issuer_proof_verified", "current_event_link")}
                    for item in result.get("rows", ())]
            return {"source": route, **result, "provenance": {"source": "completed_answer", "key": source["key"],
                                                              "author_kind": source["author_kind"], "candidates": refs}}
        if route == "tx.candidate" and not args and row.get("operation") is not None:
            found = await deps_ledger.transactions(ctx.refs, tx_id=row["operation"], limit=1)
            return _result(route, [tx_fields(item, receipt=False) for item in found])
        if route == "tx.search_fact" and set(args) == {"fact", "counterparty"}:
            party = _literal(args["counterparty"], answer, minimum=5)
            source = next((m for m in facts(row) if m["key"] == args["fact"]), None)
            if not party or source is None:
                return {"status": "invalid"}
            return await _search(ctx, party, Decimal(source["amount"]), source["currency"],
                                 date.fromisoformat(source["event_day"]), source=route,
                                 provenance={"source": source["source"], "key": source["key"],
                                             "date_kind": "event_occurrence_day"})
        if route == "tx.search" and set(args) == {"counterparty", "amount", "currency", "day"}:
            party = _literal(args["counterparty"], answer, minimum=5)
            amount, currency, day = (_literal(args[key], answer) for key in ("amount", "currency", "day"))
            if (not party or not amount or not currency or not day or not re.fullmatch(r"[A-Za-z]{3,4}", currency)
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)):
                return {"status": "invalid"}
            number = _number(amount)
            if number is None:
                return {"status": "invalid"}
            return await _search(ctx, party, number, currency, date.fromisoformat(day), source=route)
        return {"status": "unavailable" if route is None else "invalid"}
    except (ValueError, InvalidOperation):
        return {"status": "invalid"}
    except Exception as exc:  # noqa: BLE001 - unavailable is distinct from not found
        log.warning("financier evidence unavailable: %s", type(exc).__name__)
        return {"status": "unavailable"}


async def verify(row: dict, policy: Policy, ctx: Ctx, proof: str) -> bool:
    """Recheck the exact association and current confirmed scope before accepting a verdict."""
    if not allowed(row, policy):
        return False
    try:
        if row.get("tx_id") and proof == f"tx:{row['tx_id']}":
            return bool(await deps_ledger.transactions(ctx.refs, tx_id=row["tx_id"], limit=1))
        if proof.startswith("obligation:"):
            linked = await deps_plan.evidence_obligations(ctx.refs, row["event_id"], "")
            return len(linked) == 1 and linked[0]["linked"] and proof == f"obligation:{linked[0]['id']}"
    except Exception as exc:  # noqa: BLE001 - source became unavailable or changed
        log.warning("financier evidence verification: %s", type(exc).__name__)
    return False


def final_prompt(messages: list[dict], observation: dict) -> list[dict]:
    return [{"role": "system", "content": messages[0]["content"] + "\n" + FINAL}, *messages[1:],
            {"role": "user", "content": masked_json(observation, default=str)}]
