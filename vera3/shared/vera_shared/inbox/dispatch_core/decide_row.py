"""Apply the shared decision and route it for the current inbox row."""
from __future__ import annotations

import asyncio

from vera_shared.inbox import addressing, doubts, receipt_text, repo
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.dispatch_core import jira
from vera_shared.inbox.dispatch_core.decide import Decision, Ports, decide
from vera_shared.inbox.policy import QUESTION, load_policy, resolve_project
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.inbox.routing import HANDOVER, JIRA_ONLY, PRIVATE_PROJECT, SKIP
from vera_shared.office import decision_kind
from vera_shared.office.fitness import ROLE_LABELS


def _own_result(decision: Decision) -> str:
    """The outcome of an input that the dispatcher finishes itself. Empty means that an Office task is needed."""
    verdict = decision.verdict
    if verdict is None or verdict.needs_executor is True:
        return ""
    if decision.reaction == "reply_needed":
        return receipt_text.outcome(verdict.result or verdict.summary or verdict.reason)
    if (decision.reaction != "assign" or verdict.needs_executor is not False
            or (verdict.task or {}).get("type") in HANDOVER):
        return ""
    return receipt_text.outcome(verdict.result)


def _route(decision: Decision) -> Row:
    reaction, verdict = decision.reaction, decision.verdict
    linked, outcome, own = None, "", False
    if reaction == "needs_owner":
        route = "memory"
    elif (decision.project == "itstep" and decision.project_confirmed
          or decision.project in JIRA_ONLY and reaction == "security_alert"):
        # A threat stays a threat when the project is only a guess: the owner gets the alarm, not a question.
        route = "work"
    elif decision.project == "itstep" and reaction in ("assign", "reply_needed", "to_finance"):
        route, reaction = "memory", "needs_owner"
    elif reaction == "assign":
        if decision.linked_task:
            route, linked = "linked", decision.linked_task
        elif verdict and verdict.same_task_id:
            route, reaction = "memory", "needs_owner"
        elif outcome := _own_result(decision):
            # No second reader is needed: the receipt keeps the result, nothing goes to the Office.
            # An answer that the owner still has to send keeps the input waiting.
            route, own = "memory", True
            reaction = "reply_needed" if verdict and verdict.needs_reply else "no_action"
        else:
            proposed = (verdict.task or {}).get("type") if verdict else None
            route = proposed if proposed in ROLE_LABELS else "ops"
    elif reaction == "reply_needed" and (outcome := _own_result(decision)):
        route = "memory"
    else:
        route = {"reply_needed": "reply", "spam": "noise", "security_alert": "ops",
                 "to_finance": "finance"}.get(reaction, "memory")
        if route in SKIP and verdict:
            outcome = receipt_text.outcome(verdict.reason)
    question = None
    if reaction == "needs_owner":
        question = (QUESTION if decision.decided_by in {"rule:unknown_project", "rule:project_conflict"}
                    else receipt_text.brief(verdict.question if verdict else None)
                    or "Как поступить с этим сообщением?")
    brief = receipt_text.brief((verdict.task or {}).get("title")) if verdict and reaction == "assign" else ""
    # Only a sure verdict that asks names the kind. A question of the code or of an unsure model has none.
    matter = (verdict.matter if verdict and question and verdict.reaction == "needs_owner"
              and decision.decided_by.startswith("queue:") else None)
    return {"question": question, "matter": matter, "owner_decision": decision_kind.for_owner([matter]),
            "brief": brief, "outcome": outcome, "policy": decision.policy.receipt if decision.policy else None,
            "route": route, "own": own, "linked": linked, "review": reaction == "needs_owner", "save": reaction != "spam",
            "project": decision.project, "owner_context": verdict.summary if verdict and question else None,
            "_dispatcher": {"item_id": decision.item_id, "by": decision.decided_by,
                            "confidence": verdict.confidence if verdict else None,
                            "reaction": reaction, "attempts": decision.attempts,
                            "served_model": decision.served_model,
                            # An unsure model does not wake the owner, DOT and Duet look first.
                            # What needs no action is not urgent, whatever the text shouts.
                            "urgent": bool(verdict and verdict.urgent and decision.decided_by not in jira.UNSURE
                                           and verdict.reaction not in ("spam", "no_action", "expected")
                                           and reaction not in ("spam", "no_action", "expected")),
                            "agent_instruction": bool(verdict and verdict.agent_instruction)}}


def _route_unplaced(decision: Decision) -> Row:
    """No project is known. What needs nobody is closed, a payment goes to finance, the rest needs a department."""
    result = _route(decision)
    # The rules were borrowed, so the receipt must not name their project.
    for key in ("project", "policy"):
        result.pop(key)
    result["own"] = False
    if result["route"] in ("memory", "noise") and not result["review"] or decision.reaction == "to_finance":
        return result
    result.update(route="memory", linked=None, review=True)
    named = inbox_project_key(decision.verdict.project) if decision.verdict else None
    if named in JIRA_ONLY:
        result["project"] = named
        if decision.reaction == "security_alert":
            result.update(route="work", review=False)
    return result


async def decide_row(ports: Ports, ticket: Row, row: Row, budget: float) -> tuple[Row, Decision | None]:
    """The only triage of an input. This service and the fallback in the Pult call the same function."""
    if waiting := doubts.still_waiting(ticket, row):
        return waiting, None
    async with asyncio.timeout(budget):
        item = await repo.get("event", str(row["id"]))
        if item is None:
            raise LookupError("inbox_item_missing")
        choice = row.get("_project_choice") or await resolve_project(row)
        unplaced = bool(choice.question and row.get("_unplaced"))
        if choice.question and not unplaced:
            return {"route": "memory", "review": True, "save": True, "question": choice.question,
                    "project": choice.project, "evidence": choice.evidence}, None
        guessed = jira.guessed(choice)
        if guessed:
            row["_unplaced"] = True
        project = PRIVATE_PROJECT if unplaced else choice.project
        policy = (None if unplaced else row.get("_policy")) or await load_policy(project, "dispatcher", event=row)
        answer = row.get("owner_answer")
        # A new lease is a new attempt. With the key of an earlier one the Broker returns its old answer, or 409.
        prefix = f"d1-live-{ticket['fence']}"
        extra = {}
        if example := row.get("_related_example"):
            extra["related_example"] = example
        if agent := row.get("answer_agent"):
            extra["answer_agent"] = agent
        decision = await decide(item, ports, idem_prefix=prefix, live=True, project=project, unplaced=unplaced or guessed,
                                policy=policy, owner_answer=answer, renew_budget=bool(row.get("_renew_budget")), **extra)
    result = {**(_route_unplaced if unplaced or guessed else _route)(decision), "evidence": choice.evidence}
    result = jira.apply(result, row, choice, decision)
    result = doubts.settle(
        result, row, decision.verdict, decision.second,
        confirmed=choice.reason == "verified", waits=ticket.get("triage_waits", 0))
    return await addressing.apply(result, row, waits=ticket.get("triage_waits", 0)), decision
