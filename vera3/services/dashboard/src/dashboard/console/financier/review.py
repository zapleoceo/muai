"""Разбор одной операции (T1 §17.3, «днём»).

Порядок: проверки кодом (`review_assess`: объяснение по коду F5, правило владельца первым → пара перевода между
своими счетами без модели → кандидат платежа плана → кандидат чека) → предложения кодом (`review_propose`) →
модель, если операция осталась неизвестной: разбор уходит событием роли движка (`engine_role`), которая видит
операцию с текстом банка, свои счета и статус сверки → отметка разбора. Платёж, который назвал сам банк
(`bank_rule`), до модели не доходит.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from vera_shared.finance.explain_rules import identifies
from vera_shared.finance.recipient_name import seller_name
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    bank_rule,
    own_transfer,
    pair_questions,
    review_assess,
    review_memory,
    review_propose,
    suggestions,
    text_questions,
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
from dashboard.console.financier.tools import Ctx, plain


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


async def _ask_rest(tx: dict[str, Any], similar: dict[str, Any]) -> None:
    """Прежний отказ касался других операций: о новых задаётся свой вопрос, без модели."""
    if tx["id"] in similar["tx_ids"]:
        name = tx["counterparty_raw"]
        question = (f"Новые операции получателя «{seller_name(name)}», о них ещё не спрашивали. Что это за платежи?" if identifies(name)
                    else f"Операции, где вместо имени получателя указано «{name}». Что это за платежи? Ответ нужен на каждую.")
        await suggestions.ask_owner(tx["id"], {
            "question": question, "source": "group_rest", "similar": plain(similar)})


async def join_group(tx: dict[str, Any], refs: set[str], similar: dict[str, Any]) -> None:
    """Группу уже разбирали: операция входит в открытый вопрос о ней, а если его нет, о ней спрашивают. Получатель не
    назван: объяснение одной операции к другим не относится, подходит только вопрос."""
    asked, rest = await pair_questions.join(
        refs, similar, ("question", "explanation") if identifies(tx["counterparty_raw"]) else ("question",))
    if rest and not asked and not await pair_questions.returning(tx["id"]):
        await _ask_rest(tx, rest)
    # Получателя источник назвал позже: прежний вопрос об одной операции не остаётся рядом с общим о группе.
    await pair_questions.close_covered(tx["id"], utc_naive_now())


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
    elif engine and not backlog and not (out["explained"] or found.evidence or found.code) and await text_questions.settles(tx):
        out["reason"], engine = NO_DATA, None  # в очереди старых операций то же самое решает `gate.by_code`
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
            if similar:
                await join_group(tx, ctx.refs, similar)
            mark = f"m{rules_version(found.policy)}"
    await settle(tx, found, mark, started)
    return out
