"""Проход по очереди старых операций: ограниченная пачка, сначала код, затем модель, без записи денег."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.inbox.policy import load_policy
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    agent,
    backlog_queue,
    bank_offers,
    bank_rule,
    deps_ledger,
    event_queue,
    event_review,
    flag,
    hidden_offers,
    one_question,
    own_transfer,
    owner_rules,
    pair_questions,
    resume,
    suggestions,
    text_questions,
    transfer_scan,
)
from dashboard.console.financier.backlog_queue import account_group
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.gate import (
    OWN_TRANSFER,
    WAIT,
    Gate,
    by_code,
    rules_version,
)
from dashboard.console.financier.review import assess, review_tx, tx_print
from dashboard.console.financier.tools import Ctx

log = logging.getLogger(__name__)

BATCH = 50
MODEL_REVIEWS = 5
RECHECK = 20  # открытых предложений о переводах сверяется за проход
FRESH = timedelta(days=2)


async def _one(ctx: Ctx, tx_id: int) -> dict[str, Any] | None:
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    return found[0] if isinstance(found, list) and found else None


async def _step(tx: dict[str, Any], ctx: Ctx, ask: agent.Ask | None, gate: Gate) -> str:
    out = None
    try:
        context = suggestions.fingerprint(sorted(ctx.refs), tx_print(tx))
        async with resume.checkpoint(ask, f"tx:{tx['id']}", context) as bound:
            out = await review_tx(tx, ctx, bound, gate)
            if out["reason"] == WAIT:
                raise resume.Deferred  # разбор отложен, номер уже отправленного задания Брокера сохраняется
    except resume.Deferred:
        return out["reason"] if out else "pending"
    except Exception as exc:  # noqa: BLE001 — одна операция не роняет проход; тип ошибки — в журнал
        log.warning("financier backlog: tx %s: %s", tx["id"], type(exc).__name__)
        await suggestions.remember(await suggestions.failure_subject(tx["id"]), tx_print(tx), "error")
        return "failed"
    return "unchanged" if out["skipped"] else out["reason"] or ("explained" if out["explained"] else "reviewed")


def _accepted(found: dict[str, suggestions.GroupAnswer]) -> set[str]:
    return {group for group, answer in found.items() if answer.spreads}


async def _reopened(found: dict[str, suggestions.GroupAnswer]) -> list[str]:
    """Отказ распространять ответ: группа и её необъяснённые операции, разобранные до отказа, нужны в очереди снова."""
    subjects: list[str] = []
    for group, answer in found.items():
        if answer.rejected_at and answer.rest:
            subjects += await suggestions.settled_before(
                [group, *(f"tx:{ident}" for ident in answer.rest["tx_ids"])], answer.rejected_at)
    return subjects


async def _share_answers(refs: set[str]) -> set[str]:
    """Ответ владельца по одной операции доходит до остальной группы одним предложением. Проводки не меняются."""
    found = await backlog_queue.answers(refs)
    for group, answer in found.items():
        withdrawn = await suggestions.share_answer(group, answer)
        if withdrawn and answer.rest and not answer.shared:  # прежнее предложение снято: о группе нужно спросить
            await suggestions.forget([group, *(f"tx:{ident}" for ident in answer.rest["tx_ids"])])
    await suggestions.forget(await _reopened(found))
    return _accepted(found)


async def _still_pair(ctx: Ctx, key: str, tx_id: int) -> bool | None:
    """Верна ли пара сейчас. None — проверить нельзя: недоступный источник не доказывает, что пары нет."""
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    if isinstance(found, Unavailable):
        return None
    if not found:
        return False  # операции нет или её счёт вышел из подтверждённого контура
    checked = await assess(found[0], ctx)
    if checked.out["missing"]:
        return None
    return bool(checked.transfer and checked.transfer.key == key)


async def _recheck_transfers(ctx: Ctx, after: int) -> int:
    """Открытые пары сверяются с нынешними данными: банк мог уточнить операцию, могла прийти третья похожая.

    За проход не больше `RECHECK`, по кругу. Ответ: после какого предложения продолжать.
    """
    batch = await own_transfer.opened(after, RECHECK)
    for _, key, tx_ids in batch:
        if await _still_pair(ctx, key, tx_ids[0]) is False:
            await own_transfer.expire(key, tx_ids)
    return batch[-1][0] if len(batch) == RECHECK else 0


async def _retry_events(ctx: Ctx, ask: agent.Ask | None, gate: Gate) -> dict[str, int]:
    """События, у которых кончились попытки дневного прохода, — на бесплатных ключах и в остатке предела разборов."""
    if ask is None or gate.failed or gate.left <= 0:
        return {"retried": 0, "failed": 0}
    handled, failed = await event_review.review_events(ctx, ask, gate.left, retry=True)
    return {"retried": handled, "failed": failed}


async def backlog_pass(ctx: Ctx, ask: agent.Ask | None = None) -> dict[str, Any] | None:
    """Одна пачка. Курсор хранится в базе: перезапуск продолжает круг, ни одна запись из очереди не выпадает."""
    if not await backlog_queue.ready():
        return None
    learned = await owner_rules.learn_quietly(ctx.refs)  # до отбора: новое правило сразу возвращает свои операции
    before = await backlog_queue.state()
    saved = before.get("transfers") or {}
    recheck = await _recheck_transfers(ctx, int(saved.get("recheck") or 0))
    scan = await transfer_scan.advance(ctx.refs, saved)
    bank = await transfer_scan.advance(ctx.refs, before.get("bank") or {}, bank_rule.waiting)
    now = utc_naive_now()
    version = rules_version(await load_policy("personal", "finance"))
    await hidden_offers.narrow(ctx.refs, now)
    await hidden_offers.recheck_rules(ctx.refs)
    cursor, gate = int(before.get("cursor") or 0), Gate(MODEL_REVIEWS, await _share_answers(ctx.refs))
    await one_question.refresh(ctx.refs, version, now)
    waiting = await resume.pending_transactions(resume.BACKLOG)
    elsewhere = set(await resume.pending_transactions())
    queue = await backlog_queue.due(ctx.refs, version, now, fresh=(now - FRESH).replace(tzinfo=UTC), after=cursor,
                                    limit=BATCH, skip=elsewhere.union(waiting), paired=scan.waiting, banked=bank.waiting)
    result: Counter[str] = Counter()
    for tx_id in [*waiting, *queue]:
        if tx_id in queue:
            cursor = tx_id
        tx = await _one(ctx, tx_id)
        if tx is not None:
            result[await _step(tx, ctx, ask, gate)] += 1
    await bank_offers.refresh(ctx.refs)
    handled = {*waiting, *queue}
    scan = scan.without(handled)
    await pair_questions.refresh(ctx.refs, version, utc_naive_now(), scan.waiting)
    asked = await text_questions.refresh(ctx.refs, version, utc_naive_now(), before.get("texts") or {},
                                         touched=handled, paired=scan.waiting)
    events = await _retry_events(ctx, ask, gate)
    body = {"at": now.isoformat(), "cursor": cursor, "rules_version": version, "result": dict(sorted(result.items())),
            "owner_rules": learned,
            **await backlog_queue.progress(ctx.refs, version, utc_naive_now(), scan.waiting,
                                           await bank_rule.unreviewed(ctx.refs, bank.waiting)),
            "bank": {"cursor": bank.cursor, "waiting": bank.without(handled).waiting}, "texts": asked.place,
            "transfers": {"recheck": recheck, "cursor": scan.cursor, "waiting": scan.waiting},
            "events": {**await event_queue.progress(), **events}}
    await backlog_queue.save_state(body)
    return body


async def guarded(ctx: Ctx, ask: agent.Ask) -> None:
    """Сбой очереди виден в её состоянии и не мешает ночному проходу. Без FINANCIER_BACKLOG=on не делает ничего."""
    if not flag.backlog_enabled():
        return
    try:
        await backlog_pass(ctx, ask)
    except Exception as exc:  # noqa: BLE001
        log.warning("financier backlog: %s", type(exc).__name__)
        if await backlog_queue.ready():
            await backlog_queue.save_state({**await backlog_queue.state(), "failed_at": utc_naive_now().isoformat(),
                                            "error_kind": type(exc).__name__})


async def dry_run(ctx: Ctx, now: datetime) -> dict[str, Any]:
    """Отчёт по всей очереди только кодом: ничего не пишет и не зовёт модель. Отдаёт числа без содержания.

    Журнал операций не прочитан: чисел нет, `queue` равен None. Ноль означает только пустую очередь.
    """
    paired = await own_transfer.unreviewed(ctx.refs)
    if isinstance(paired, Unavailable):
        return {**paired.as_dict(), "error": "источник недоступен", "queue": None}
    version = rules_version(await load_policy("personal", "finance"))
    outcome: Counter[str] = Counter()
    groups: set[str] = set()
    answers = await backlog_queue.answers(ctx.refs)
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
    return {"available": True, "queue": len(ids), "outcome": dict(sorted(outcome.items())), "groups": len(groups),
            **await backlog_queue.progress(ctx.refs, version, now, paired)}
