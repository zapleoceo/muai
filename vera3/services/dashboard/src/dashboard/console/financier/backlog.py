"""Проход по очереди старых операций: пачка за пачкой по кругу, сначала код, остальное уходит модели через движок."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.inbox.policy import load_policy
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    backlog_answers,
    backlog_groups,
    backlog_queue,
    backlog_state,
    bank_offers,
    bank_rule,
    deps_ledger,
    event_queue,
    flag,
    gate,
    hidden_offers,
    one_question,
    own_transfer,
    pair_questions,
    review_memory,
    suggestion_groups,
    text_questions,
    transfer_scan,
)
from dashboard.console.financier.gate import (
    OWN_TRANSFER,
    Deferred,
    Engine,
    by_code,
    rules_version,
)
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.review import review_tx
from dashboard.console.financier.review_assess import assess, tx_print
from dashboard.console.financier.tools import Ctx

log = logging.getLogger(__name__)

BATCH = 500  # операций за проход, по одной: вся очередь проходит за часы и не занимает базу запросами разом
RECHECK = 20  # открытых предложений о переводах сверяется за проход
FRESH = timedelta(days=2)


async def _one(ctx: Ctx, tx_id: int) -> dict[str, Any] | None:
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    return found[0] if found else None


async def _step(tx: dict[str, Any], ctx: Ctx, engine: Engine | None) -> str:
    try:
        out = await review_tx(tx, ctx, engine)
    except Deferred:
        return "pending"
    except Exception as exc:  # noqa: BLE001 — одна операция не роняет проход; тип ошибки — в журнал
        log.warning("financier backlog: tx %s: %s", tx["id"], type(exc).__name__)
        await review_memory.remember(await review_memory.failure_subject(tx["id"]), tx_print(tx), "error")
        return "failed"
    return "unchanged" if out["skipped"] else out["reason"] or ("explained" if out["explained"] else "reviewed")


def _accepted(found: dict[str, suggestion_groups.GroupAnswer]) -> set[str]:
    return {group for group, answer in found.items() if answer.spreads}


async def _reopened(found: dict[str, suggestion_groups.GroupAnswer]) -> list[str]:
    """Отказ распространять ответ: группа и её необъяснённые операции, разобранные до отказа, нужны в очереди снова."""
    subjects: list[str] = []
    for group, answer in found.items():
        if answer.rejected_at and answer.rest:
            subjects += await review_memory.settled_before(
                [group, *(f"tx:{ident}" for ident in answer.rest["tx_ids"])], answer.rejected_at)
    return subjects


async def _share_answers(refs: set[str]) -> set[str]:
    """Ответ владельца по одной операции доходит до остальной группы одним предложением. Проводки не меняются."""
    found = await backlog_answers.answers(refs)
    for group, answer in found.items():
        withdrawn = await suggestion_groups.share_answer(group, answer)
        if withdrawn and answer.rest and not answer.shared:  # прежнее предложение снято: о группе нужно спросить
            await review_memory.forget([group, *(f"tx:{ident}" for ident in answer.rest["tx_ids"])])
    await review_memory.forget(await _reopened(found))
    return _accepted(found)


async def _still_pair(ctx: Ctx, key: str, tx_id: int) -> bool:
    """Верна ли пара сейчас. Сбой чтения прерывает проход: он не доказывает, что пары нет."""
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    if not found:
        return False  # операции нет или её счёт вышел из подтверждённого контура
    checked = await assess(found[0], ctx)
    return bool(checked.transfer and checked.transfer.key == key)


async def _recheck_transfers(ctx: Ctx, after: int) -> int:
    """Открытые пары сверяются с нынешними данными: банк мог уточнить операцию, могла прийти третья похожая.

    За проход не больше `RECHECK`, по кругу. Ответ: после какого предложения продолжать.
    """
    batch = await own_transfer.opened(after, RECHECK)
    for _, key, tx_ids in batch:
        if not await _still_pair(ctx, key, tx_ids[0]):
            await own_transfer.expire(key, tx_ids)
    return batch[-1][0] if len(batch) == RECHECK else 0


async def backlog_pass(ctx: Ctx, model: bool = False) -> dict[str, Any]:
    """Одна пачка. Курсор хранится в базе: перезапуск продолжает круг, ни одна запись из очереди не выпадает."""
    with backlog_groups.one_reading():
        return await _batch(ctx, model)


async def _batch(ctx: Ctx, model: bool) -> dict[str, Any]:
    before = await backlog_state.state()
    saved = before.get("transfers") or {}
    recheck = await _recheck_transfers(ctx, int(saved.get("recheck") or 0))
    scan = await transfer_scan.advance(ctx.refs, saved)
    bank = await transfer_scan.advance(ctx.refs, before.get("bank") or {}, bank_rule.waiting)
    now = utc_naive_now()
    version = rules_version(await load_policy("personal", "finance"))
    await hidden_offers.narrow(ctx.refs, now)
    await hidden_offers.recheck_rules(ctx.refs)
    answered = await _share_answers(ctx.refs)
    cursor = int(before.get("cursor") or 0)
    engine = await gate.engine(ctx.refs, backlog=True, answered=answered) if model else None
    await one_question.refresh(ctx.refs, version, now)
    busy = await gate.waiting(backlog=True) | await gate.waiting(backlog=False)
    queue = await backlog_queue.due(ctx.refs, version, now, fresh=(now - FRESH).replace(tzinfo=UTC), after=cursor,
                                    limit=BATCH, skip=busy, paired=scan.waiting, banked=bank.waiting)
    result: Counter[str] = Counter()
    for tx_id in queue:
        cursor = tx_id
        tx = await _one(ctx, tx_id)
        if tx is not None:
            result[await _step(tx, ctx, engine)] += 1
    await bank_offers.refresh(ctx.refs)
    handled = set(queue)
    scan = scan.without(handled)
    await pair_questions.refresh(ctx.refs, version, utc_naive_now(), scan.waiting)
    asked = await text_questions.refresh(ctx.refs, version, utc_naive_now(), before.get("texts") or {},
                                         touched=handled, paired=scan.waiting)
    body = {"at": now.isoformat(), "cursor": cursor, "rules_version": version, "result": dict(sorted(result.items())),
            **await backlog_queue.progress(ctx.refs, version, utc_naive_now(), scan.waiting,
                                           await bank_rule.unreviewed(ctx.refs, bank.waiting)),
            "bank": {"cursor": bank.cursor, "waiting": bank.without(handled).waiting}, "texts": asked.place,
            "transfers": {"recheck": recheck, "cursor": scan.cursor, "waiting": scan.waiting},
            "events": await event_queue.progress()}
    await backlog_state.save_state(body)
    return body


async def guarded(ctx: Ctx) -> None:
    """Сбой очереди виден в её состоянии и не мешает ночному проходу. Без FINANCIER_BACKLOG=on не делает ничего."""
    if not flag.backlog_enabled():
        return
    try:
        await backlog_pass(ctx, model=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("financier backlog: %s", type(exc).__name__)
        await backlog_state.save_state({**await backlog_state.state(), "failed_at": utc_naive_now().isoformat(),
                                        "error_kind": type(exc).__name__})


async def dry_run(ctx: Ctx, now: datetime) -> dict[str, Any]:
    """Отчёт по всей очереди только кодом: ничего не пишет и не зовёт модель. Отдаёт числа без содержания."""
    paired = await own_transfer.unreviewed(ctx.refs)
    version = rules_version(await load_policy("personal", "finance"))
    outcome: Counter[str] = Counter()
    groups: set[str] = set()
    answers = await backlog_answers.answers(ctx.refs)
    answered = _accepted(answers)
    ids = await backlog_queue.due(ctx.refs, version, now, fresh=now.replace(tzinfo=UTC), limit=100_000, paired=paired)
    ids = sorted({*ids, *(int(subject[3:]) for subject in await _reopened(answers) if subject.startswith("tx:"))})
    for tx_id in ids:
        tx = await _one(ctx, tx_id)
        if tx is None:
            continue
        found = await assess(tx, ctx)
        if found.out["bank_rule"]:
            outcome[bank_rule.REASON] += 1
            continue
        decision, group = by_code(tx, found, answered), account_group(tx)
        if found.out["explained"]:
            outcome["explained"] += 1
        elif found.transfer:
            outcome[OWN_TRANSFER] += 1
        elif found.evidence:
            outcome["plan" if found.item else "receipt" if found.linked else f"vera_{found.vera['status']}"] += 1
        elif decision:
            outcome[decision] += 1
        elif group:
            outcome["group"] += 1
            groups.add(group)
    return {"queue": len(ids), "outcome": dict(sorted(outcome.items())), "groups": len(groups),
            **await backlog_queue.progress(ctx.refs, version, now, paired)}
