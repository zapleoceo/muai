"""Решение по одному входящему: правило → правила владельца → контекст → очередь (T1 §4.3).

Только вычисляет решение и шаги; ничего не пишет. Результат записывает `live.py`.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from vera_shared.inbox.contracts import InboxItem
from vera_shared.inbox.dispatch_core.context_client import ContextResult
from vera_shared.inbox.dispatch_core.owner_rules import OwnerRules
from vera_shared.inbox.dispatch_core.prompt import build_prompt, has_text, read_text
from vera_shared.inbox.dispatch_core.queue_types import QueueResult
from vera_shared.inbox.dispatch_core.rules import FALLBACK, NO_CONTEXT, NO_TEXT, by_rule
from vera_shared.inbox.dispatch_core.trace import SLA_MS, Trace, sla_state
from vera_shared.inbox.dispatch_core.verdict import (
    BadVerdict,
    Verdict,
    cut_codes,
    parse_verdict,
    with_marks,
)
from vera_shared.inbox.policy import BOTH, Policy, confidence_threshold, load_policy
from vera_shared.inbox.project_prompts import default_project_prompt
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.inbox.routing import JIRA_ONLY, LOW_CONFIDENCE, SECOND_OUTAGE
from vera_shared.timeutil import utc_naive_now

CONTEXT_UNTIL_MS = 1_800
# Модель зовётся, пока до SLA остаётся запас на запись решения.
MODEL_UNTIL_MS = SLA_MS - 3_000
QUEUE_DEADLINE_S = 8.7
MIN_MODEL_S = 0.5


class ContextPort(Protocol):
    async def event(self, _event_id: int, budget_ms: int, /) -> ContextResult: ...


class QueuePort(Protocol):
    queue: str

    async def readiness_error(self) -> str | None: ...

    async def ask(self, messages: list[dict[str, str]], _deadline_s: float, idem_key: str, /) -> QueueResult: ...


@dataclass(frozen=True)
class Ports:
    context: ContextPort
    queue: QueuePort
    owner_rules: Callable[[], Awaitable[OwnerRules]]
    clock: Callable[[], datetime] = utc_naive_now
    project_rules: Callable[[str], Awaitable[str | None]] | None = None
    # A stronger model that looks again when the first one is not sure. None: no second look.
    second: QueuePort | None = None


@dataclass
class Decision:
    item_id: int
    reaction: str
    decided_by: str
    decision_ms: int
    sla_state: str
    received_at: datetime
    decided_at: datetime
    rules_version: str | None = None
    verdict: Verdict | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    linked_task: str | None = None
    project: str | None = None
    project_confirmed: bool = False
    usage: list[dict[str, Any]] = field(default_factory=list)
    served_model: str | None = None
    policy: Policy | None = None
    # What the stronger model thought when it was not sure either.
    second: Verdict | None = None


def _attempts(queue: str, result: QueueResult) -> list[dict[str, Any]]:
    tried = [s for s in result.route.get("steps") or [] if isinstance(s, dict)]
    if not tried:
        return [{"queue": queue, "step": None, "provider": result.chosen.get("provider"),
                 "model": result.chosen.get("model"),
                 "ms": result.ms, "outcome": result.outcome, "error_kind": result.error_kind}]
    return [{"queue": queue, "step": n, "provider": s.get("provider"), "model": s.get("model"),
             "ms": s.get("ms"), "outcome": s.get("outcome"), "error_kind": None}
            for n, s in enumerate(tried, 1)]


def _decided_by(queue: str, result: QueueResult) -> str:
    route = result.route
    tried = route.get("steps") or []
    version = route.get("version")
    return f"queue:{route.get('queue') or queue}@{version if version is not None else '?'}/{len(tried) or '?'}"[:128]


async def _context(item: InboxItem, trace: Trace, ports: Ports) -> tuple[dict[str, Any] | None, bool]:
    """The context, and whether it is complete. A failed or partial read says nothing about an empty input."""
    if item.source_kind != "event" or not item.source_ref.isdecimal():
        trace.add("context", "skip", "no_event")
        return None, True
    budget_ms = int(trace.left_s(CONTEXT_UNTIL_MS) * 1000)
    found = await ports.context.event(int(item.source_ref), budget_ms)
    trace.add("context", "ok" if found.outcome in ("ok", "degraded") else "fail", found.outcome)
    return found.context, found.outcome == "ok"


def _sure(verdict: Verdict) -> bool:
    return verdict.valid_confidence and verdict.confidence >= confidence_threshold()


async def _second_look(ports: Ports, messages: list[dict[str, str]], left_s: float, idem_key: str, trace: Trace,
                       attempts: list[dict[str, Any]], usage: list[dict[str, Any]],
                       ) -> tuple[Verdict, QueueResult, str] | tuple[str, Verdict | None]:
    """The same question to a stronger model. Without a sure answer: the rule that names why, and its unsure verdict."""
    if ports.second is None or left_s < MIN_MODEL_S:
        trace.add("second_look", "skip", "no_time" if ports.second else "off")
        return SECOND_OUTAGE if ports.second else LOW_CONFIDENCE, None
    result = await ports.second.ask(messages, left_s, idem_key + "-second")
    if result.usage.get("job_id"):
        usage.append(result.usage)
    attempts.extend(_attempts(ports.second.queue, result))
    if result.outcome != "ok":
        trace.add("second_look", "fail", result.outcome)
        return SECOND_OUTAGE, None
    try:
        verdict = parse_verdict(result.text)
    except BadVerdict as e:
        trace.add("second_look", "fail", f"bad_json:{e}")
        return SECOND_OUTAGE, None
    sure = _sure(verdict)
    trace.add("second_look", "ok" if sure else "fail", None if sure else "low_confidence")
    return (verdict, result, ports.second.queue) if sure else (LOW_CONFIDENCE, verdict)


async def decide(item: InboxItem, ports: Ports, *, idem_prefix: str, live: bool = False,
                 project: str | None = None, policy: Policy | None = None,
                 owner_answer: str | None = None, renew_budget: bool = False,
                 related_example: dict | None = None, unplaced: bool = False,
                 answer_agent: str | None = None) -> Decision:
    received = item.received_at or item.occurred_at or ports.clock()
    trace = Trace(received_at=received, clock=ports.clock)
    budget = Trace(received_at=ports.clock(), clock=ports.clock) if renew_budget else trace
    trace.add("picked", "ok")
    project = inbox_project_key(project)
    project_confirmed = project is not None
    usage: list[dict[str, Any]] = []

    def done(reaction: str, decided_by: str, breach: str | None = None, **extra: Any) -> Decision:
        ms = trace.elapsed_ms()
        state = sla_state(ms, breach)
        trace.add("decided", "ok", f"{reaction} {state}")
        return Decision(item_id=item.id, reaction=reaction, decided_by=decided_by, decision_ms=ms,
                        sla_state=state, received_at=received, decided_at=ports.clock(),
                        steps=trace.steps, project=project, project_confirmed=project_confirmed,
                        usage=usage, policy=policy, **extra)

    if live:
        policy = policy or await load_policy(project, "dispatcher")
        if not policy.allowed or policy.project != project or policy.agent != "dispatcher":
            return done("needs_owner", "rule:unknown_project")
        trace.add("policy", "ok", project)
    hit = by_rule(item, ports.clock())
    # An explicit owner reread includes older open questions. Age alone is not a verdict.
    if hit and not (hit.rule == "archive" and related_example and "examples" in related_example):
        trace.add("rule", "ok", hit.rule)
        return done(hit.reaction, f"rule:{hit.rule}")
    trace.add("rule", "skip")
    rules = (OwnerRules(BOTH + "\nПравила агента dispatcher:\n" + policy.agent_rules,
                        str(policy.receipt["agent_version"]), "policy") if policy else await ports.owner_rules())
    trace.add("owner_rules", "ok", f"{rules.origin}:{rules.version}")
    context, complete = await _context(item, budget, ports)
    if not has_text(item, context):
        if not complete:
            trace.add("model", "skip", "no_context")
            return done(NO_CONTEXT.reaction, f"rule:{NO_CONTEXT.rule}", "breach_model", rules_version=rules.version)
        trace.add("model", "skip", "no_text")
        return done(NO_TEXT.reaction, f"rule:{NO_TEXT.rule}", rules_version=rules.version)
    profile = (policy.project_rules if policy else
               await ports.project_rules(project) if project and ports.project_rules else None)
    if project and not profile:
        profile = default_project_prompt(project)
    queue = ports.queue.queue
    attempts: list[dict[str, Any]] = []
    idem_key = f"{idem_prefix}-{item.id}"
    while True:
        deadline = budget.left_s(MODEL_UNTIL_MS)
        if not live:
            deadline = min(QUEUE_DEADLINE_S, deadline)
        if deadline < MIN_MODEL_S:
            trace.add("model", "skip", "no_time")
            return done(FALLBACK.reaction, f"rule:{FALLBACK.rule}", "breach_model",
                        rules_version=rules.version, attempts=attempts)
        if project and profile:
            trace.add("project_rules", "ok", project)
        prompt = build_prompt(rules, item, context, project=project, project_rules=profile, owner_answer=owner_answer,
                              related_example=related_example, answer_agent=answer_agent,
                              extra_rules=policy.extra if policy else "")
        result = await ports.queue.ask(prompt.messages(), deadline, idem_key)
        if result.usage.get("job_id"):
            usage.append(result.usage)
        attempts.extend(_attempts(queue, result))
        if result.outcome != "ok":
            trace.add("model", "fail", result.outcome)
            breach = "breach_queue" if result.refused or result.outcome == "queue_absent" else "breach_model"
            return done(FALLBACK.reaction, f"rule:{FALLBACK.rule}", breach,
                        rules_version=rules.version, attempts=attempts)
        try:
            verdict = cut_codes(parse_verdict(result.text), read_text(item, context))
        except BadVerdict as e:
            trace.add("model", "fail", f"bad_json:{e}")
            return done(FALLBACK.reaction, f"rule:{FALLBACK.rule}", "breach_model",
                        rules_version=rules.version, attempts=attempts, served_model=result.served_model)
        trace.add("model", "ok", result.chosen.get("model"))
        if live and not _sure(verdict):
            trace.add("model", "fail", "low_confidence")
            look = await _second_look(ports, prompt.messages(), budget.left_s(MODEL_UNTIL_MS), idem_key,
                                      trace, attempts, usage)
            if len(look) == 2:
                second = cut_codes(look[1], read_text(item, context)) if look[1] else None
                return done("needs_owner", look[0], verdict=with_marks(verdict, second),
                            second=with_marks(second, verdict) if second else None,
                            rules_version=rules.version, attempts=attempts, served_model=result.served_model)
            found, result, queue = look
            verdict = with_marks(cut_codes(found, read_text(item, context)), verdict)
        if unplaced:
            # The project only lends its rules. The model may name another one, that is not a conflict.
            break
        if project:
            task_project = inbox_project_key((verdict.task or {}).get("project"))
            other = next((name for name in (verdict.project, task_project) if name not in (None, project)), None)
            if other:
                trace.add("project_rules", "fail", "project_conflict")
                threat = verdict.reaction == "security_alert"
                if threat and other in JIRA_ONLY:
                    project, project_confirmed = other, False
                return done("security_alert" if threat else "needs_owner", "rule:project_conflict", verdict=verdict,
                            rules_version=rules.version, attempts=attempts, served_model=result.served_model)
            break
        if not verdict.project:
            break
        project = verdict.project
        profile = await ports.project_rules(project) if ports.project_rules else None
        if not profile:
            break
        idem_key = f"{idem_prefix}-{item.id}-project-{project}"
    candidates = (context or {}).get("open_tasks")
    linked = verdict.same_task_id if isinstance(candidates, list) and verdict.same_task_id in candidates else None
    return done(verdict.reaction, _decided_by(queue, result), rules_version=rules.version,
                verdict=verdict, attempts=attempts, linked_task=linked, served_model=result.served_model)
