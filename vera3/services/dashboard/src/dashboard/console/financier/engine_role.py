"""Финансист as an engine role: the model turns of the passes, one event per operation or inbox handoff.

`prepare` and `apply` may repeat and write nothing. A proposal, a question and the record of the kind of the
operation (`tx.record`) are stored in `Done.effect` together with the review mark. An unusable answer asks the model
again after the pause of the engine, without a limit of repeats. The role is private: the engine erases the texts at
the end, and the outcome and the reasons written here name no person and no sum.
"""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.redact_boundary import redact_messages
from vera_shared.timeutil import utc_naive_now

from dashboard.console.department import roles
from dashboard.console.financier import (
    agent,
    deps_ledger,
    event_evidence,
    event_review,
    flag,
    pair_agent,
    review,
    review_assess,
    review_memory,
    review_propose,
    service,
    suggestions,
    tools,
)
from dashboard.console.financier.gate import BACKLOG, EVENT, ID, by_group, rules_version
from dashboard.console.financier.gate import KNOWN as GROUP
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
    await pair_agent.schedule()


async def _operation(ctx: tools.Ctx, tx_id: int) -> Row | None:
    found = await deps_ledger.transactions(ctx.refs, tx_id=tx_id, limit=1)
    return found[0] if found else None


def _request(row: Row, messages: list[Row], memo: Row) -> roles.Request:
    data = row["data"]["payload"]
    if row.get("correction"):  # the last answer was not usable, the model is told why
        messages = [*messages, {"role": "user", "content": f"Прошлый ответ не принят: {row['correction']}. Ответь по протоколу."}]
    options: Row = {"response_format": {"type": "json_object"}, "temperature": 0}
    if data["backlog"]:
        options["workflow"] = BACKLOG
    return roles.Request(redact_messages(messages), options, memo)


def _reviewed(tx: Row, found: review_assess.Assessment, mark: str, at: datetime, memo: Row | None = None) -> Effect:
    async def effect() -> None:
        await review_propose.propose(tx, found)
        for write in memo["writes"] if memo else ():
            # Записанная операция сама уходит из очереди вопросов владельцу (`owner_queue`).
            await (tools.record(write, set(found.refs)) if write["kind"] == tools.RECORD else suggestions.apply(write))
        await review.settle(tx, found, mark, at)
        if memo and memo["group"]:
            await review_memory.remember(memo["group"], rules_version(found.policy), "done")
    return effect


def _joined(tx: Row, found: review_assess.Assessment, at: datetime) -> Effect:
    async def effect() -> None:
        await review_propose.propose(tx, found)
        await review.settle(tx, found, f"m{rules_version(found.policy)}", at)
    return effect


async def _begin(data: Row, ctx: tools.Ctx) -> Row | roles.Done:
    if (tx := await _operation(ctx, data["tx_id"])) is None:
        return roles.Done(GONE)
    at = utc_naive_now()
    found = await review_assess.assess(tx, ctx)
    if review_memory.settled(await review_memory.seen(f"tx:{tx['id']}"), found.print):
        return roles.Done(KNOWN)
    if found.out["explained"] or found.transfer:
        return roles.Done(KNOWN, _reviewed(tx, found, "d", at))
    if found.out["bank_rule"] or found.undone or found.code:
        return roles.Done(KNOWN, _reviewed(tx, found, "d", at))
    if not found.evidence and review.unnamed(tx):
        return roles.Done(KNOWN, _reviewed(tx, found, "d", at))
    decision, similar = await by_group(tx, ctx.refs, found)
    if decision == GROUP:
        return roles.Done(KNOWN, _joined(tx, found, at))
    group = account_group(tx) if similar else None
    return tools.plain({"print": found.print, "at": at.isoformat(), "event": review.model_event(tx, found, similar, await deps_ledger.own_accounts(ctx.refs)),
                        "vera": found.vera, "similar": similar, "group": group, "turns": [], "writes": []})


async def _prepare_operation(row: Row, ctx: tools.Ctx) -> roles.Request | roles.Done:
    data = row["data"]["payload"]
    memo = row.get("memo") or await _begin(data, ctx)
    if isinstance(memo, roles.Done):
        return memo
    policy = await review_assess.finance_policy()
    messages = agent.build_messages(memo["event"], policy.prompt)
    return _request(row, [*messages, *memo["turns"]], memo)


async def _apply_operation(row: Row, text: str, ctx: tools.Ctx) -> roles.Done | roles.Again:
    memo = row["memo"]
    if (tx := await _operation(ctx, row["data"]["payload"]["tx_id"])) is None:
        return roles.Done(GONE)
    if (reply := agent.parse(text)) is None:
        return roles.Again(UNUSABLE)
    if "done" not in reply:
        name, args = agent.choice(reply)
        writes = list(memo["writes"])
        scoped = replace(ctx, tx_id=tx["id"], reconciliation=memo["vera"], similar=memo["similar"], writes=writes)
        turns = [*memo["turns"], *agent.exchange(text, name, await tools.call(name, args, scoped))]
        return roles.Again(f"Инструмент {name if name in tools.BY_NAME else 'неизвестен'}",
                           memo={**memo, "turns": turns, "writes": writes})
    if not agent.summary(reply).strip():
        return roles.Again(UNUSABLE)
    found = await review_assess.assess(tx, ctx)
    if found.print != memo["print"]:
        return roles.Again("Данные операции изменились во время разбора", memo={})
    if review_memory.settled(await review_memory.seen(f"tx:{tx['id']}"), found.print):
        return roles.Done(KNOWN)
    at = datetime.fromisoformat(memo["at"])
    return roles.Done(f"Разобрано. Записей, предложений и вопросов: {len(memo['writes'])}",
                      _reviewed(tx, found, f"m{rules_version(found.policy)}", at, memo))


def _decided(now: event_review.Handover, result: tuple[str, str]) -> roles.Done:
    async def effect() -> None:
        await event_review.save(now.row, now.policy, now.previous, result)
    return roles.Done(event_review.LABELS[result[0]], effect)


def _evidence_decided(now: event_review.Handover, result: tuple[str, str], observation: Row) -> roles.Done:
    async def effect() -> None:
        receipt = {"input": event_evidence.input_key(now.row, now.policy),
                   "status": observation.get("status"), "source": observation.get("source"),
                   "confirmed": observation.get("confirmed"),
                   **({"provenance": observation["provenance"]} if observation.get("provenance") else {})}
        await event_review.save(now.row, now.policy, now.previous, result, evidence=receipt)
    return roles.Done(event_review.LABELS[result[0]], effect)


def _project_decided(now: event_review.Handover, project: str | None) -> roles.Done:
    async def effect() -> None:
        await event_review.save_project(now, project)
    return roles.Done("Маршрут проекта определён" if project else "Проект остался не определён", effect)


async def _prepare_event(row: Row, ctx: tools.Ctx) -> roles.Request | roles.Done:
    data = row["data"]["payload"]
    now = await event_review.handover(data["event_id"])
    if now is None or now.decided:
        return roles.Done(KNOWN)
    # A previous-version or ordinary queued event must not spend a second model
    # turn on the new evidence contract; only its exact new job may do so.
    if ((now.evidence or data.get("evidence_input") is not None)
            and (not now.evidence or data.get("evidence_input") != now.input)):
        return roles.Done("Контракт проверки свидетельства изменился")
    if now.routing:
        prompt = await event_review.project_question(now.row)
        return (_request(row, prompt, {"input": now.input, "project_route": True})
                if prompt is not None else _project_decided(now, None))
    if now.repair and now.row.get("terminal_question") == "resolved":
        return _decided(now, ("clarify", now.previous.get("reason") or event_review._NO_SUM))
    asked = await event_review.question(now.row, now.policy, ctx, evidence=True) if now.evidence else await event_review.question(now.row, now.policy, ctx)
    if now.evidence:
        if not isinstance(asked, list):
            return _evidence_decided(now, ("clarify", event_evidence.MISSING), {"status": "unavailable"})
        memo = row.get("memo") or {}
        if memo.get("evidence") == "final" and memo.get("input") == now.input:
            return _request(row, event_evidence.final_prompt(asked, memo["observation"]), memo)
        # Replace the original no-tools protocol with exactly one route selection.
        return _request(row, [{"role": "system", "content": asked[0]["content"] + "\n" + event_evidence.GUIDE}, *asked[1:]],
                        {"input": now.input, "evidence": "lookup"})
    if asked is None:
        return roles.Done(GONE)
    if isinstance(asked, tuple):
        return _decided(now, asked)
    return _request(row, asked, {"input": now.input})


async def _apply_event(row: Row, text: str, ctx: tools.Ctx | None = None) -> roles.Done | roles.Again:
    now = await event_review.handover(row["data"]["payload"]["event_id"])
    if now is None or now.decided or now.input != row["memo"]["input"]:
        return roles.Done("Событие изменилось, проход поставит его заново")
    if row["memo"].get("project_route"):
        if not now.routing:
            return roles.Done("Маршрут проекта уже определён")
        return _project_decided(now, event_review.project_verdict(text, now.row["route_candidates"]))
    if now.routing:
        return roles.Done("Требуется отдельный выбор проекта")
    stage = row["memo"].get("evidence")
    if stage and not now.evidence:
        return roles.Done("Свидетельства уже проверены")
    if stage and ctx is None:
        ctx = await service.context(datetime.now(UTC))
    if stage == "lookup":
        assert ctx is not None
        choice = agent.parse(text)
        observation = await event_evidence.lookup(now.row, now.policy, ctx, choice or {})
        if observation["status"] in {"unavailable", "denied", "invalid", "not_found"}:
            return _evidence_decided(now, ("clarify", now.previous.get("reason") or event_evidence.MISSING), observation)
        return roles.Again("Проверить найденное свидетельство",
                           memo={"input": now.input, "evidence": "final", "observation": tools.plain(observation)})
    if stage == "final":
        assert ctx is not None
        observation = row["memo"]["observation"]
        try:
            decision, reason = event_review.verdict(text)
            if decision != "clarify":
                proof = (agent.parse(text) or {}).get("evidence")
                if not observation.get("confirmed") or proof != observation["confirmed"]:
                    return _evidence_decided(now, ("clarify", event_evidence.MISSING), observation)
                if not await event_evidence.verify(now.row, now.policy, ctx, proof):
                    return _evidence_decided(now, ("clarify", event_evidence.MISSING),
                                             {**observation, "status": "stale", "confirmed": None})
            return _evidence_decided(now, (decision, reason), observation)
        except (TypeError, ValueError):
            return _evidence_decided(now, ("clarify", event_evidence.MISSING), observation)
    try:
        return _decided(now, event_review.verdict(text))
    except (TypeError, ValueError):
        return roles.Again(UNUSABLE)


async def prepare(row: Row) -> Any:
    if row["kind"] == pair_agent.KIND:
        return await pair_agent.prepare(row)
    ctx = await service.context(datetime.now(UTC))
    return await (_prepare_event if row["kind"] == EVENT else _prepare_operation)(row, ctx)


async def apply(row: Row, answer: roles.Answer) -> Any:
    if row["kind"] == pair_agent.KIND:
        return await pair_agent.apply(row, answer)
    ctx = await service.context(datetime.now(UTC))
    if row["kind"] == EVENT:
        return await _apply_event(row, answer.text, ctx)
    return await _apply_operation(row, answer.text, ctx)


ROLE = roles.Role(id=ID, title=CATALOG[ID][0], queue=CATALOG[ID][2], prepare=prepare, apply=apply,
                  enabled=flag.enabled, intake=intake, private=True,
                  billing="subscription_only", models=MODELS)  # it reads the texts of the operations, see `service.context`
