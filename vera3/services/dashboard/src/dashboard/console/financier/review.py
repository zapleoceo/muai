"""Разбор одной операции (T1 §17.3, «днём»). Финансист только предлагает, денежных фактов не пишет.

Порядок: проверки кодом (`review_assess`: объяснение по коду F5, правило владельца первым → пара перевода между
своими счетами без модели → кандидат платежа плана → кандидат чека) → предложения кодом (`review_propose`) →
модель, если операция осталась неизвестной (видит минимальные поля операции, связанных чеков и статус
сверки без текста и идентификаторов кандидатов) → отметка разбора. Результаты сохраняются в `financier_suggestions`.
Платёж, который назвал сам банк (`bank_rule`), до модели не доходит.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from vera_shared.finance.explain_rules import identifies
from vera_shared.finance.recipient_name import seller_name
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    agent,
    bank_rule,
    own_transfer,
    pair_questions,
    resume,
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
    UNDONE,
    WAIT,
    Gate,
    by_group,
    exhausted,
    rules_version,
)
from dashboard.console.financier.handoff import TRANSACTION, Handoff
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.minimal import plan_fields, tx_fields
from dashboard.console.financier.tools import Ctx, plain


def model_event(tx: dict[str, Any], found: review_assess.Assessment, similar: dict[str, Any] | None, *,
                texts: bool = False) -> dict[str, Any]:
    event = {"task": "explain_transaction", "transaction": tx_fields(tx, receipt=bool(found.linked), texts=texts),
             "candidate_plan_item": plan_fields(found.item), "vera_reconciliation": found.vera}
    if similar:
        event["similar_transactions"] = {k: v for k, v in similar.items() if k != "tx_ids"}
    return event


async def _hand_over(tx: dict[str, Any], engine: Handoff, found: review_assess.Assessment) -> None:
    if exhausted(await review_memory.seen(await review_memory.failure_subject(tx["id"]))):
        raise RuntimeError("financier review attempts are used up")
    await engine.put(TRANSACTION, f"tx:{tx['id']}:{found.print}", {"tx_id": tx["id"]})
    raise resume.Deferred


async def _judge(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | Handoff, found: review_assess.Assessment,
                 similar: dict[str, Any] | None) -> None:
    if isinstance(ask, Handoff):
        await _hand_over(tx, ask, found)
    if isinstance(ask, resume.Broker):
        ask.context = suggestions.fingerprint(ask.context, found.print, found.linked)
    scoped = replace(ctx, tx_id=tx["id"], reconciliation=plain(found.vera), similar=plain(similar))
    result = await agent.run(plain(model_event(tx, found, similar)), scoped, ask, rules=found.policy.prompt)
    if result.outcome != "done" or not result.summary.strip():
        raise RuntimeError("financier model review did not produce a result")
    found.out["agent"], found.out["model"] = result.outcome, result.model
    found.out["suggested"] += sum(1 for c in result.calls if c.startswith("suggest.") or c == "owner.ask")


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


async def review_tx(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | Handoff | None = None,
                    gate: Gate | None = None) -> dict[str, Any]:
    started = utc_naive_now()
    found = await review_assess.assess(tx, ctx)
    out, receipt_ids = found.out, {e["event_id"] for e in found.linked}
    subject = f"tx:{tx['id']}"
    previous = await review_memory.seen(subject)
    if review_memory.settled(previous, found.print):
        out["skipped"] = True
        if gate is not None and previous["outcome"] == "done":
            await review_memory.remember(subject, previous["fingerprint"], "done", at=started)
        await review_memory.remember_receipts(tx["id"], receipt_ids, found.print)
        await bank_rule.remember(tx, out["bank_rule"])
        return out
    if out["bank_rule"]:
        out["reason"], ask = bank_rule.REASON, None  # платёж назвал сам банк: модель и вопрос не нужны
    elif ask is not None and gate is None and not (out["explained"] or found.evidence or found.code) and await text_questions.settles(tx):
        out["reason"], ask = NO_DATA, None  # в очереди старых операций то же самое решает `gate.by_code`
    out["suggested"] = await review_propose.propose(tx, found)
    mark = "d"
    if found.transfer:
        out["reason"] = OWN_TRANSFER
    elif found.undone:
        out["reason"] = UNDONE
    elif found.code:
        out["reason"] = out["reason"] or BY_CODE
    elif not out["explained"] and ask is not None:
        resumed = isinstance(ask, resume.Broker) and bool(ask.steps)
        decision, similar = (await gate.decide(tx, ctx.refs, found, resumed=resumed) if gate
                             else await by_group(tx, ctx.refs, found))
        out["reason"] = None if decision == MODEL else decision
        if decision == WAIT:
            return out
        if decision == MODEL:
            if gate:
                async with gate.model(found):
                    await _judge(tx, ctx, ask, found, similar)
            else:
                await _judge(tx, ctx, ask, found, similar)
                if similar:  # следующие операции группы войдут в этот же вопрос
                    await review_memory.remember(account_group(tx), rules_version(found.policy), "done")
        if decision == KNOWN and similar:
            await join_group(tx, ctx.refs, similar)
        if decision in (MODEL, KNOWN):
            mark = f"m{rules_version(found.policy)}"
    await settle(tx, found, mark, started)
    return out
