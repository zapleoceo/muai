"""Разбор одной операции (T1 §17.3, «днём»). Финансист только предлагает, денежных фактов не пишет.

Порядок: объяснение по коду F5 (правило владельца первым) → пара перевода между своими счетами (без модели) → кандидат платежа плана (сумма и окно —
это лишь кандидат) → кандидат чека (видимое событие, не занятое D3 и не отклонённое владельцем) →
модель, если операция осталась неизвестной (видит минимальные поля операции, связанных чеков и статус
сверки без текста и идентификаторов кандидатов). Результаты сохраняются в `financier_suggestions`.
Платёж, который назвал сам банк (`bank_rule`), до модели не доходит.
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from vera_shared.finance import auto_journal
from vera_shared.finance.explain_rules import identifies
from vera_shared.finance.recipient_name import numbered, seller_name
from vera_shared.inbox.policy import Policy, load_policy
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    agent,
    bank_rule,
    by_code,
    deps,
    deps_ledger,
    deps_plan,
    own_transfer,
    pair_questions,
    resume,
    suggestions,
    text_questions,
)
from dashboard.console.financier.deps import Unavailable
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
from dashboard.console.financier.matching import account_group, plan_item_for
from dashboard.console.financier.minimal import plan_fields, tx_fields
from dashboard.console.financier.question_text import Operation, question
from dashboard.console.financier.tools import Ctx, plain

PLAN_HORIZON = timedelta(days=45)
PLAN_CONFIDENCE = 0.6
RECEIPT_CONFIDENCE = 0.5


def tx_print(tx: dict[str, Any]) -> str:
    return suggestions.fingerprint(tx["id"], tx["amount"], tx.get("currency"), tx.get("counterparty_raw"),
                                   tx.get("description"))


def _tx_day(tx: dict[str, Any]) -> date:
    day = tx.get("day") or tx["at"].date()
    return date.fromisoformat(day) if isinstance(day, str) else day


async def _plan_candidate(tx: dict[str, Any], out: dict[str, Any], ctx: Ctx) -> Any:
    # Окно считается от даты операции: старая операция сверяется со своим платежом, ответ со временем не меняется.
    day = _tx_day(tx)
    feed = await deps_plan.open_plan(ctx.refs, day - PLAN_HORIZON, day + PLAN_HORIZON)
    if isinstance(feed, Unavailable):
        out["missing"].append(feed.dep)
        return None
    return plan_item_for(tx, feed)


async def _vera_check(tx: dict[str, Any], out: dict[str, Any]) -> tuple[list[dict], list[dict], dict]:
    linked = await deps.linked_receipts(tx["id"])
    if isinstance(linked, Unavailable):
        out["missing"].append(linked.dep)
        return [], [], {"status": "unavailable", "confirmed": 0}
    if linked:
        return linked, [], {"status": "confirmed", "confirmed": len({e["event_id"] for e in linked})}
    amount, currency, at = Decimal(str(tx["amount"])), tx.get("currency"), tx["at"]
    if not currency or not amount:
        return [], [], {"status": "missing_transaction_fields", "confirmed": 0}
    events = await deps.money_near(amount, currency, at, tx_id=tx["id"])
    if isinstance(events, Unavailable):
        out["missing"].append(events.dep)
        return [], [], {"status": "unavailable", "confirmed": 0}
    check = {"status": "candidate" if len(events) == 1 else "ambiguous" if events else "not_found",
             "window": "operation", "days_each_side": 3, "matches": len(events), "confirmed": 0}
    if events:
        return [], events, check
    day = _tx_day(tx)
    start = day.replace(day=1)
    end = start + timedelta(days=monthrange(day.year, day.month)[1])
    context = await deps.money_near(amount, currency, at, tx_id=tx["id"], period=(start, end))
    if isinstance(context, Unavailable):
        check["month_available"] = False
        return [], [], check
    check = {"status": "candidate" if len(context) == 1 else "ambiguous" if context else "not_found",
             "window": "calendar_month", "from": start, "through": end - timedelta(days=1),
             "matches": len(context), "confirmed": 0}
    # Broad matches may inform a question. They never create a receipt-link proposal.
    return [], context, check


async def _suggest(tx: dict[str, Any], item: Any, events: list[dict[str, Any]], explained: bool) -> int:
    made = []
    if item is not None:
        made.append(await suggestions.suggest(
            "plan_paid", f"{tx['id']}:{item['id']}", {"title": item.get("title"), "amount": item.get("amount"),
                                                      "due_on": item.get("due_on")},
            tx_id=tx["id"], target_id=item["id"], confidence=PLAN_CONFIDENCE))
        if not explained:
            made.append(await suggestions.suggest(
                "explanation", str(tx["id"]), {"explanation": f"Платёж по плану: {item.get('title')}",
                                               "source": "plan_candidate"},
                tx_id=tx["id"], confidence=PLAN_CONFIDENCE))
    if len(events) == 1:
        event = events[0]
        made.append(await suggestions.suggest(
            "event_link", f"{tx['id']}:{event['event_id']}", {"origin": event.get("origin"),
                                                              "excerpt": (event.get("excerpt") or "")[:300]},
            tx_id=tx["id"], target_id=event["event_id"], confidence=RECEIPT_CONFIDENCE))
    return sum(1 for m in made if m is True)


@dataclass
class Assessment:
    """Итог проверок кодом. Ничего не записано, модель не вызвана."""

    out: dict[str, Any]
    policy: Policy
    item: Any
    linked: list[dict[str, Any]]
    events: list[dict[str, Any]]
    vera: dict[str, Any]
    print: str
    rule: dict[str, Any] | None = None  # объяснение кодом F5, если есть
    pair: own_transfer.Pair | None = None  # перевод между своими счетами, половиной которого может быть операция
    contested: bool = False  # у одной из половин есть объяснение, платёж плана, чек или платёж назвал сам банк
    unsure: bool = False  # вторую половину проверить не удалось: пару пока не предлагаем, но и не снимаем
    refs: frozenset[str] = frozenset()  # контур разбора: по нему правило владельца записывается само
    code: by_code.Decision | None = None  # что код запишет сам, без вопроса и предложения

    @property
    def transfer(self) -> own_transfer.Pair | None:
        """Пара объясняет операцию вместо модели, если ни у одной из половин нет ничего сильнее догадки."""
        return None if self.contested else self.pair

    @property
    def evidence(self) -> bool:
        return bool(self.item or self.linked or self.events)

    @property
    def undone(self) -> bool:
        """Владелец отменил запись по правилу, другого основания у операции нет: спрашивает код, а не модель."""
        return bool(self.out.get("undone")) and not (self.evidence or self.out["bank_rule"] or self.transfer)

    @property
    def searched(self) -> bool:
        return self.vera["status"] != "unavailable" and self.vera.get("month_available", True)


async def finance_policy() -> Policy:
    policy = await load_policy("personal", "finance")
    if not policy.allowed:
        raise RuntimeError("finance policy unavailable")
    return policy


async def _claimed(tx_id: int, ctx: Ctx) -> tuple[bool, list[str]]:
    """Есть ли у второй половины пары что-то сильнее догадки и какие источники не ответили."""
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    if isinstance(found, Unavailable):
        return False, [found.dep]
    if not found:
        return True, []
    check: dict[str, Any] = {"missing": []}
    item = await _plan_candidate(found[0], check, ctx)
    rule, linked = await deps_plan.rule_explanation(found[0]), await deps.linked_receipts(tx_id)
    missing = [*check["missing"], *(source.dep for source in (rule, linked) if isinstance(source, Unavailable))]
    strong = item or isinstance(rule, dict) or isinstance(linked, list) and linked or await bank_rule.find(found[0])
    return bool(strong), missing


async def assess(tx: dict[str, Any], ctx: Ctx) -> Assessment:
    out: dict[str, Any] = {"tx_id": tx["id"], "explained": False, "suggested": 0, "skipped": False,
                           "agent": None, "model": None, "missing": [], "reason": None}
    policy = await finance_policy()
    rule = await deps_plan.rule_explanation(tx)
    if isinstance(rule, Unavailable):
        out["missing"].append(rule.dep)
    out["explained"] = isinstance(rule, dict)
    item = await _plan_candidate(tx, out, ctx)
    linked, events, vera = await _vera_check(tx, out)
    out["bank_rule"] = None if out["explained"] or item else await bank_rule.find(tx)
    full = suggestions.fingerprint(tx_print(tx), policy.receipt, item and item["id"], vera,
                                   sorted(e["event_id"] for e in events),
                                   sorted((e["event_id"], str(e.get("occurred_at")), str(e.get("amount")),
                                           str(e.get("currency")), str(e.get("origin"))) for e in linked))
    if ctx.texts and linked:  # the model reads these words, so a corrected receipt opens the operation again
        full = suggestions.fingerprint(full, sorted((e["event_id"], str(e.get("excerpt"))) for e in linked))
    if out["bank_rule"]:
        full = suggestions.fingerprint(full, out["bank_rule"])
    if out["explained"]:
        full = suggestions.fingerprint(full, rule.get("rule"), rule.get("explanation"))
    elif undone := await deps_plan.undone_rules([tx["id"]]):
        out["undone"] = True
        full = suggestions.fingerprint(full, sorted(undone))
    pair = await own_transfer.pair_of(tx, ctx.refs)
    if isinstance(pair, Unavailable):
        out["missing"].append(pair.dep)
        pair = None
    contested, unsure = bool(out["explained"] or item or linked or out["bank_rule"]), False
    if pair and not contested:
        claimed, missing = await _claimed(pair.other(tx["id"]), ctx)
        out["missing"].extend(missing)
        unsure = bool(missing) and not claimed
        contested = claimed or unsure
    if pair:
        full = suggestions.fingerprint(full, pair.key, contested)
    found = Assessment(out, policy, item, linked, events, vera, full, rule if out["explained"] else None,
                       pair, contested, unsure, frozenset(ctx.refs))
    if not out["explained"]:
        found.code = await by_code.decide(tx, ctx.refs, pair=found.transfer, bank=bool(out["bank_rule"]),
                                          free=not (found.evidence or found.undone or pair))
    if found.code:
        found.print = suggestions.fingerprint(found.print, found.code.rule)
    return found


def model_event(tx: dict[str, Any], found: Assessment, similar: dict[str, Any] | None, *,
                texts: bool = False) -> dict[str, Any]:
    event = {"task": "explain_transaction", "transaction": tx_fields(tx, receipt=bool(found.linked), texts=texts),
             "candidate_plan_item": plan_fields(found.item), "vera_reconciliation": found.vera}
    if similar:
        event["similar_transactions"] = {k: v for k, v in similar.items() if k != "tx_ids"}
    return event


async def _hand_over(tx: dict[str, Any], engine: Handoff, found: Assessment) -> None:
    if exhausted(await suggestions.seen(await suggestions.failure_subject(tx["id"]))):
        raise RuntimeError("financier review attempts are used up")
    await engine.put(TRANSACTION, f"tx:{tx['id']}:{found.print}", {"tx_id": tx["id"]})
    raise resume.Deferred


async def _judge(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | Handoff, found: Assessment,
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


async def propose(tx: dict[str, Any], found: Assessment) -> int:
    """Предложения по коду: платёж плана, объяснение по нему, единственный чек рядом с операцией, объяснение
    по правилу из ответа владельца (`suggestions.rule_offer`, сама операция не меняется) и пара перевода."""
    near = found.events if found.vera.get("window") == "operation" else []
    made = await _suggest(tx, found.item, near, found.out["explained"])
    rule = found.rule
    if found.pair and rule and rule.get("explained_by") == auto_journal.BY_RULE and await auto_journal.release(tx["id"]):
        # Вторая половина перевода загрузилась позже: записанный текст правила снимается и только предлагается.
        rule = await deps_plan.rule_explanation(tx)
        if not isinstance(rule, dict):
            rule, made = None, made + await _ask_undone(tx)
    # Половину пары, похожей на перевод себе, правило само не объясняет: оно только предлагается, решает владелец.
    if rule and rule.get("source_ref") and not found.pair and await deps_plan.apply_rule(tx["id"], found.refs):
        rule, found.out["auto"] = None, rule["rule_id"]  # записано кодом: прежнее открытое предложение снимается
    made += await suggestions.rule_offer(tx["id"], rule)
    if found.undone:
        made += await _ask_undone(tx)
    if found.code and await found.code.write(found.refs):
        found.out.update(auto=found.code.rule, bank_rule=None, explained=True)
        if found.transfer:
            await own_transfer.applied(found.transfer)
        else:
            await pair_questions.close_single([tx["id"]], utc_naive_now())
        return made
    if found.transfer:
        return made + await own_transfer.propose(found.transfer)
    if found.code and not found.out["bank_rule"]:
        raise RuntimeError("the operation changed during the review")  # разбор повторится
    if found.pair and not found.unsure:
        await own_transfer.retract(tx["id"], found.pair)
    return made


async def settle(tx: dict[str, Any], found: Assessment, mark: str, at: datetime) -> None:
    """Операция разобрана: отметка способа разбора, учтённые чеки и снятый счётчик сбоев."""
    subject, print_ = f"tx:{tx['id']}", f"{mark}:{found.print}"
    previous = await suggestions.seen(subject)
    await suggestions.remember(subject, print_, "done", at=at)
    await suggestions.remember_receipts(tx["id"], {e["event_id"] for e in found.linked}, print_)
    if not found.unsure:  # без отметки операция вернётся в очередь, когда источник ответит
        await own_transfer.remember(tx["id"], found.pair, print_)
    if previous and previous["outcome"] == "done":
        await suggestions.remember(f"retry:{subject}", tx_print(tx), "done")
    await bank_rule.remember(tx, found.out["bank_rule"])


async def _ask_rest(tx: dict[str, Any], similar: dict[str, Any]) -> None:
    """Прежний отказ касался других операций: о новых задаётся свой вопрос, без модели."""
    if tx["id"] in similar["tx_ids"]:
        name = tx["counterparty_raw"]
        question = (f"Новые операции получателя «{seller_name(name)}», о них ещё не спрашивали. Что это за платежи?" if identifies(name)
                    else f"Операции, где вместо имени получателя указано «{name}». Что это за платежи? Ответ нужен на каждую.")
        await suggestions.ask_owner(tx["id"], {
            "question": question, "source": "group_rest", "similar": plain(similar)})


async def join_group(tx: dict[str, Any], refs: set[str], similar: dict[str, Any], refused: bool) -> None:
    """Группу уже разбирали. Получатель не назван: разбор одной операции других не объясняет, о них спрашивают всегда."""
    if identifies(tx["counterparty_raw"]):
        joined, rest = await pair_questions.join(refs, similar)
        asked = joined or not (refused or numbered(tx["counterparty_raw"]) or rest != similar)
    else:
        asked, rest = await pair_questions.join(refs, similar, ("question",))
    if rest and not asked:
        await _ask_rest(tx, rest)
    # Получателя источник назвал позже: прежний вопрос об одной операции не остаётся рядом с общим о группе.
    await pair_questions.close_covered(tx["id"], utc_naive_now())


async def _ask_undone(tx: dict[str, Any]) -> int:
    """Владелец отменил запись по своему правилу: операция снова видна ему вопросом, модель для этого не нужна."""
    about = question([Operation(tx.get("counterparty_raw"), tx.get("description"), Decimal(str(tx["amount"])),
                                tx.get("currency"), _tx_day(tx))])
    return int(await suggestions.ask_owner(tx["id"], {
        "question": f"Прежнее объяснение снято. {about}", "source": UNDONE}) is True)


async def review_tx(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | Handoff | None = None,
                    gate: Gate | None = None) -> dict[str, Any]:
    started = utc_naive_now()
    found = await assess(tx, ctx)
    out, receipt_ids = found.out, {e["event_id"] for e in found.linked}
    subject = f"tx:{tx['id']}"
    previous = await suggestions.seen(subject)
    if suggestions.settled(previous, found.print):
        out["skipped"] = True
        if gate is not None and previous["outcome"] == "done":
            await suggestions.remember(subject, previous["fingerprint"], "done", at=started)
        await suggestions.remember_receipts(tx["id"], receipt_ids, found.print)
        await bank_rule.remember(tx, out["bank_rule"])
        return out
    if out["bank_rule"]:
        out["reason"], ask = bank_rule.REASON, None  # платёж назвал сам банк: модель и вопрос не нужны
    elif ask is not None and gate is None and not (out["explained"] or found.evidence or found.code) and await text_questions.settles(tx):
        out["reason"], ask = NO_DATA, None  # в очереди старых операций то же самое решает `gate.by_code`
    out["suggested"] = await propose(tx, found)
    mark = "d"
    if found.transfer:
        out["reason"] = OWN_TRANSFER
    elif found.undone:
        out["reason"] = UNDONE
    elif found.code:
        out["reason"] = out["reason"] or BY_CODE
    elif not out["explained"] and ask is not None:
        resumed = isinstance(ask, resume.Broker) and bool(ask.steps)
        if gate:
            decision, similar = await gate.decide(tx, ctx.refs, found, resumed=resumed)
            refused = gate.refused
        else:
            decision, similar, refused = await by_group(tx, ctx.refs, found)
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
                    await suggestions.remember(account_group(tx), rules_version(found.policy), "done")
        if decision == KNOWN and similar:
            await join_group(tx, ctx.refs, similar, refused)
        if decision in (MODEL, KNOWN):
            mark = f"m{rules_version(found.policy)}"
    await settle(tx, found, mark, started)
    return out
