"""Финансист as an engine role: the model turns of the passes, one event per operation or inbox handoff.

`prepare` and `apply` may repeat and write nothing. A proposal passes the same checks as before and is stored in
`Done.effect` together with the review mark. The role is private: the engine erases the texts at the end, and the
outcome and the reasons written here name no person and no sum.
"""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from vera_shared.llm.agent_registry import CATALOG
from vera_shared.timeutil import utc_naive_now

from dashboard.console.department import roles
from dashboard.console.financier import (
    agent,
    deps_ledger,
    event_review,
    flag,
    resume,
    review,
    service,
    suggestions,
    text_questions,
    tools,
)
from dashboard.console.financier.deps import Unavailable
from dashboard.console.financier.gate import KNOWN as GROUP
from dashboard.console.financier.gate import by_group, rules_version
from dashboard.console.financier.handoff import ATTEMPT, EVENT, ID
from dashboard.console.financier.matching import account_group

Row = dict[str, Any]
Effect = Callable[[], Awaitable[None]]
GONE = "Операции больше нет в личном контуре"
KNOWN = "Уже разобрано, модель не нужна"
UNUSABLE = "Модель не дала пригодного ответа"
MODELS = ("claude-sub/claude-sonnet-5-5", "codex-sub/gpt-6.1-sol")  # the decision of the owner of 23.12.2026
_next_pass = 0.0


async def intake() -> None:
    """The daily and nightly passes in their usual rhythm. They apply the rules and put the rest here."""
    global _next_pass
    if time.monotonic() < _next_pass:
        return
    _next_pass = time.monotonic() + service.DAILY_EVERY_S
    await service.cycle(datetime.now(UTC))


async def _operation(ctx: tools.Ctx, tx_id: int) -> Row | None:
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    if isinstance(found, Unavailable):
        raise RuntimeError("ledger unavailable")
    return found[0] if found else None


def _request(data: Row, messages: list[Row], memo: Row) -> roles.Request:
    options: Row = {"response_format": {"type": "json_object"}, "max_tokens": 800, "temperature": 0}
    if data["backlog"]:
        options["workflow"] = resume.BACKLOG
    return roles.Request(messages, options, memo)


def _reviewed(tx: Row, found: review.Assessment, mark: str, at: datetime, memo: Row | None = None) -> Effect:
    async def effect() -> None:
        await review.propose(tx, found)
        for write in memo["writes"] if memo else ():
            await suggestions.apply(write)
        await review.settle(tx, found, mark, at)
        if memo and memo["group"]:
            await suggestions.remember(memo["group"], rules_version(found.policy), "done")
    return effect


def _joined(tx: Row, found: review.Assessment, at: datetime, similar: Row | None, refused: bool) -> Effect:
    async def effect() -> None:
        await review.propose(tx, found)
        if similar:
            await review.join_group(tx, set(found.refs), similar, refused)
        await review.settle(tx, found, f"m{rules_version(found.policy)}", at)
    return effect


async def _begin(data: Row, ctx: tools.Ctx) -> Row | roles.Done:
    if (tx := await _operation(ctx, data["tx_id"])) is None:
        return roles.Done(GONE)
    at = utc_naive_now()
    found = await review.assess(tx, ctx)
    if suggestions.settled(await suggestions.seen(f"tx:{tx['id']}"), found.print):
        return roles.Done(KNOWN)
    if found.out["explained"] or found.transfer:
        return roles.Done(KNOWN, _reviewed(tx, found, "d", at))
    if found.out["bank_rule"] or found.undone or found.code:
        return roles.Done(KNOWN, _reviewed(tx, found, "d", at))
    if not found.evidence and await text_questions.settles(tx):
        return roles.Done(KNOWN, _reviewed(tx, found, "d", at))
    decision, similar, refused = await by_group(tx, ctx.refs, found)
    if decision == GROUP:
        return roles.Done(KNOWN, _joined(tx, found, at, similar, refused))
    group = account_group(tx) if similar else None
    return tools.plain({"print": found.print, "at": at.isoformat(), "event": review.model_event(tx, found, similar, texts=ctx.texts),
                        "vera": found.vera, "similar": similar, "group": group, "turns": [], "writes": []})


async def _prepare_operation(row: Row, ctx: tools.Ctx) -> roles.Request | roles.Done:
    data = row["data"]["payload"]
    memo = row.get("memo") or await _begin(data, ctx)
    if isinstance(memo, roles.Done):
        return memo
    policy = await review.finance_policy()
    messages = agent.build_messages(memo["event"], policy.prompt, goal=agent.GOAL_ABOVE)
    return _request(data, [*messages, *memo["turns"]], memo)


async def _unusable(tx: Row, memo: Row, reason: str = UNUSABLE) -> roles.Fail:
    """The attempt is counted where the passes look. They ask again or stop by the same rule as before."""
    group = memo.get("group")
    version = rules_version(await review.finance_policy()) if group else ""

    async def effect() -> None:
        await suggestions.remember(await suggestions.failure_subject(tx["id"]), review.tx_print(tx), "error")
        if group:
            await suggestions.remember(group, version, "error")
    return roles.Fail(ATTEMPT + reason, effect)


async def _apply_operation(row: Row, text: str, ctx: tools.Ctx) -> roles.Done | roles.Fail | roles.Again:
    memo = row["memo"]
    if (tx := await _operation(ctx, row["data"]["payload"]["tx_id"])) is None:
        return roles.Done(GONE)
    if (reply := agent.parse(text)) is None:
        return await _unusable(tx, memo)
    if "done" not in reply:
        name, args = agent.choice(reply)
        writes = list(memo["writes"])
        scoped = replace(ctx, tx_id=tx["id"], reconciliation=memo["vera"], similar=memo["similar"], writes=writes)
        turns = [*memo["turns"], *agent.exchange(text, name, await tools.call(name, args, scoped))]
        if len(turns) >= 2 * agent.MAX_STEPS:
            return await _unusable(tx, memo)
        return roles.Again(f"Инструмент {name if name in tools.BY_NAME else 'неизвестен'}",
                           memo={**memo, "turns": turns, "writes": writes})
    if not agent.summary(reply).strip():
        return await _unusable(tx, memo)
    found = await review.assess(tx, ctx)
    if found.print != memo["print"]:
        return roles.Again("Данные операции изменились во время разбора", memo={})
    if suggestions.settled(await suggestions.seen(f"tx:{tx['id']}"), found.print):
        return roles.Done(KNOWN)
    at = datetime.fromisoformat(memo["at"])
    return roles.Done(f"Разобрано. Предложений и вопросов: {len(memo['writes'])}",
                      _reviewed(tx, found, f"m{rules_version(found.policy)}", at, memo))


def _decided(now: event_review.Handover, result: tuple[str, str] | None,
             reason: str = UNUSABLE) -> roles.Done | roles.Fail:
    async def effect() -> None:
        await event_review.save(now.row, now.policy, now.previous, result)
    return roles.Done(event_review.LABELS[result[0]], effect) if result else roles.Fail(ATTEMPT + reason, effect)


async def _prepare_event(row: Row, ctx: tools.Ctx) -> roles.Request | roles.Done | roles.Fail:
    data = row["data"]["payload"]
    now = await event_review.handover(data["event_id"])
    if now is None or now.decided:
        return roles.Done(KNOWN)
    asked = await event_review.question(now.row, now.policy, ctx)
    if asked is None:
        return roles.Done(GONE)
    if isinstance(asked, tuple):
        return _decided(now, asked)
    return _request(data, asked, {"input": now.input})


async def _apply_event(row: Row, text: str) -> roles.Done | roles.Fail:
    now = await event_review.handover(row["data"]["payload"]["event_id"])
    if now is None or now.decided or now.input != row["memo"]["input"]:
        return roles.Done("Событие изменилось, проход поставит его заново")
    try:
        return _decided(now, event_review.verdict(text))
    except (TypeError, ValueError):
        return _decided(now, None)


async def _stop(row: Row, ctx: tools.Ctx) -> roles.Done | roles.Fail:
    """The engine has no limit of repeats. The step ends here with its reason, the passes count the attempt."""
    data, reason = row["data"]["payload"], row.get("error") or "Причина не записана"
    if row["kind"] == EVENT:
        now = await event_review.handover(data["event_id"])
        return roles.Done(KNOWN) if now is None or now.decided else _decided(now, None, reason)
    tx = await _operation(ctx, data["tx_id"])
    return roles.Done(GONE) if tx is None else await _unusable(tx, row.get("memo") or {}, reason)


async def prepare(row: Row) -> Any:
    ctx = await service.context(datetime.now(UTC))
    if row.get("failures"):  # a failed model call is one attempt, as in the passes
        return await _stop(row, ctx)
    return await (_prepare_event if row["kind"] == EVENT else _prepare_operation)(row, ctx)


async def apply(row: Row, answer: roles.Answer) -> Any:
    ctx = await service.context(datetime.now(UTC))
    if row.get("failures", 0) >= suggestions.MAX_ATTEMPTS:  # the answer is kept between these repeats
        return await _stop(row, ctx)
    if row["kind"] == EVENT:
        return await _apply_event(row, answer.text)
    return await _apply_operation(row, answer.text, ctx)


ROLE = roles.Role(id=ID, title=CATALOG[ID][0], queue=CATALOG[ID][2], prepare=prepare, apply=apply,
                  enabled=flag.engine_on, intake=intake, private=True,
                  billing="subscription_only", models=MODELS)  # it reads the texts of the operations, see `service.context`
