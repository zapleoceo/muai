"""Разбор одной операции (T1 §17.3, «днём»).

Порядок: проверки кодом (`review_assess`: объяснение по коду F5, правило владельца первым → пара перевода между
своими счетами без модели → кандидат платежа плана → кандидат чека) → предложения кодом (`review_propose`) →
модель, если операция осталась неизвестной: разбор уходит событием роли движка (`engine_role`), которая видит
операцию с текстом банка, свои счета и статус сверки → отметка разбора.
Операция, которую после разбора никто не объяснил, сама встаёт в очередь вопросов владельцу (`owner_queue`).
Платёж, который назвал сам банк (`bank_rule`), до модели не доходит.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    bank_rule,
    flag,
    own_transfer,
    review_assess,
    review_memory,
    review_propose,
)
from dashboard.console.financier.gate import (
    BY_CODE,
    KNOWN,
    MODEL,
    NO_DATA,
    OWN_TRANSFER,
    TRANSACTION,
    UNDONE,
    WAIT,
    Deferred,
    Engine,
    by_group,
    rules_version,
)
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.minimal import plan_fields, tx_fields
from dashboard.console.financier.tools import Ctx


def model_event(tx: dict[str, Any], found: review_assess.Assessment, similar: dict[str, Any] | None,
                accounts: list[dict[str, Any]]) -> dict[str, Any]:
    event = {"task": "explain_transaction", "transaction": tx_fields(tx, receipt=bool(found.linked)),
             "own_accounts": accounts, "candidate_plan_item": plan_fields(found.item), "vera_reconciliation": found.vera}
    if similar:
        event["similar_transactions"] = {k: v for k, v in similar.items() if k != "tx_ids"}
    return event


async def _hand_over(tx: dict[str, Any], engine: Engine, found: review_assess.Assessment, group: str | None) -> None:
    """Модель зовёт роль движка. После сбоя разбор ждёт паузы и повторяется, предела попыток нет."""
    if not review_memory.failing(await review_memory.seen(await review_memory.failure_subject(tx["id"])), utc_naive_now()):
        await engine.put(TRANSACTION, f"tx:{tx['id']}:{found.print}", {"tx_id": tx["id"]})
        if group:
            engine.busy.add(group)
    raise Deferred


async def settle(tx: dict[str, Any], found: review_assess.Assessment, mark: str, at: datetime) -> None:
    """Операция разобрана: отметка способа разбора, учтённые чеки и снятый счётчик сбоев."""
    subject, print_ = f"tx:{tx['id']}", f"{mark}:{found.print}"
    previous = await review_memory.seen(subject)
    await review_memory.remember(subject, print_, "done", at=at)
    await review_memory.remember_receipts(tx["id"], {e["event_id"] for e in found.linked}, print_)
    await own_transfer.remember(tx["id"], found.pair, print_)
    if previous and previous["outcome"] == "done":
        await review_memory.remember(f"retry:{subject}", review_assess.tx_print(tx), "done")
    await bank_rule.remember(tx, found.out["bank_rule"])


def unnamed(tx: dict[str, Any]) -> bool:
    """Получателя банк не назвал: модели судить не о чем, об операции спросят владельца. В очереди старых операций то
    же решает `gate.by_code`. При `FINANCIER_BACKLOG=off` не действует."""
    return flag.backlog_enabled() and account_group(tx) is None


async def review_tx(tx: dict[str, Any], ctx: Ctx, engine: Engine | None = None) -> dict[str, Any]:
    """`engine` — куда отдать разбор модели; None: только код."""
    started = utc_naive_now()
    found = await review_assess.assess(tx, ctx)
    out, receipt_ids = found.out, {e["event_id"] for e in found.linked}
    subject = f"tx:{tx['id']}"
    previous = await review_memory.seen(subject)
    backlog = bool(engine and engine.backlog)
    if review_memory.settled(previous, found.print):
        out["skipped"] = True
        if backlog:
            await review_memory.remember(subject, previous["fingerprint"], "done", at=started)
        await review_memory.remember_receipts(tx["id"], receipt_ids, found.print)
        await bank_rule.remember(tx, out["bank_rule"])
        return out
    if out["bank_rule"]:
        out["reason"], engine = bank_rule.REASON, None  # платёж назвал сам банк: модель и вопрос не нужны
    elif engine and not backlog and not (out["explained"] or found.evidence or found.code) and unnamed(tx):
        out["reason"], engine = NO_DATA, None
    out["suggested"] = await review_propose.propose(tx, found)
    mark = "d"
    if found.transfer:
        out["reason"] = OWN_TRANSFER
    elif found.undone:
        out["reason"] = UNDONE
    elif found.code:
        out["reason"] = out["reason"] or BY_CODE
    elif not out["explained"] and engine is not None:
        decision, similar = await (engine.decide if backlog else by_group)(tx, ctx.refs, found)
        group = None if found.evidence else account_group(tx)
        if decision == MODEL and group in engine.busy:  # разбор группы уже у модели: один на всех похожих
            if not backlog:
                raise Deferred
            decision = WAIT
        out["reason"] = None if decision == MODEL else decision
        if decision == WAIT:
            return out
        if decision == MODEL:
            await _hand_over(tx, engine, found, group)
        if decision == KNOWN:
            mark = f"m{rules_version(found.policy)}"
    await settle(tx, found, mark, started)
    return out
