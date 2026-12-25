"""Decisions that nobody was sure of. A failure of the machinery is never a question to the owner."""
from __future__ import annotations

from typing import Protocol

from vera_shared.inbox.routing import LOW_CONFIDENCE, NO_TEXT, OUTAGES, SECOND_OUTAGE
from vera_shared.inbox.wake import TRIAGE

from dashboard.console.inbox import context, mark_read_gate
from dashboard.console.inbox.automated import is_automated
from dashboard.console.inbox.handover import JIRA_ONLY
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.routing_gate import is_simple

DOUBT_RECHECKS = 2
# Passes that a quiet doubt gives to the first triage: about seven minutes, the models are not asked meanwhile.
TRIAGE_WAITS = 3
UNTRIAGED = ("pending", "processing")
# Topics of the first triage about the lives of people.
PEOPLE = frozenset({"семья", "здоровье", "персонал", "найм"})
THREAT = "Вторая модель видит возможную угрозу, но не уверена. Это угроза?"


def recheck(ticket: Row, result: Row, *, fallback: bool) -> Row:
    """An outage says nothing about the input: look again later, `limits` ends the repeats.

    A doubt is asked again only while somebody stronger may still answer: the second model that was
    silent, or the service itself when this is its free `fallback`."""
    audit = result.get("_dispatcher") or {}
    by, doubts = audit.get("by"), ticket.get("doubts", 0)
    doubt = by == SECOND_OUTAGE or fallback and by in (LOW_CONFIDENCE, NO_TEXT)
    if by not in OUTAGES and not (doubt and doubts < DOUBT_RECHECKS):
        return result
    return {**wait_triage(result), **({"doubts": doubts + 1} if doubt else {})}


def wait_triage(result: Row) -> Row:
    """No decision yet: the input is looked at again, at once when its first triage ends."""
    kept = {key: value for key, value in result.items() if key not in ("low_confidence", "outcome")}
    return {**kept, "route": "fallback", "reaction": TRIAGE, "review": False, "question": None,
            "_dispatcher": {**(result.get("_dispatcher") or {}), "reaction": None}}


def still_waiting(ticket: Row, row: Row) -> Row | None:
    """The pass of an input whose quiet doubt waits for the first triage. It needs no model."""
    waits = ticket.get("triage_waits", 0)
    if (not 0 < waits < TRIAGE_WAITS or row.get("status") not in UNTRIAGED or row.get("owner_answer")
            or ticket.get("revisit")):
        return None
    return {"route": "fallback", "reaction": TRIAGE, "review": False, "save": True, "triage_waits": waits + 1}


class Verdict(Protocol):
    @property
    def reaction(self) -> str: ...

    @property
    def reason(self) -> str: ...


def quiet(row: Row) -> bool:
    """No person wrote it, the first triage is complete and sees no request, money, date, threat or person's matter.

    Words never prove that a live person wants nothing, so a doubt about a person always goes to DOT and Duet."""
    topics = (row.get("triage") or {}).get("topics") or []
    return (is_automated(row) and is_simple(row) and not mark_read_gate.sensitive(row)
            and PEOPLE.isdisjoint(str(topic).casefold() for topic in topics))


def settle(result: Row, row: Row, first: Verdict | None, second: Verdict | None = None, *,
           confirmed: bool = False, waits: int = 0) -> Row:
    """An unsure verdict is applied, with a mark, where a mistake can be undone: nothing is deleted or sent.

    `first` and `second` are the verdicts of the two models, `confirmed` says that the source itself names the
    project, `waits` counts the passes given to the first triage. The rest stays for DOT and Duet."""
    audit = result.get("_dispatcher") or {}
    if (first is None or audit.get("by") not in (LOW_CONFIDENCE, SECOND_OUTAGE) or first.reaction == "needs_owner"
            or row.get("owner_answer")):
        return result
    said = {verdict.reaction for verdict in (first, second) if verdict}
    if result.get("project") in JIRA_ONLY:
        if not confirmed:
            return result
        # The Office opens no cards there, so the input is only shown. An unsure threat does not alarm the owner.
        route, outcome, reaction = "work", "", None if "security_alert" in said else first.reaction
    elif second and said <= {"no_action", "spam"}:
        if is_automated(row) and row.get("status") in UNTRIAGED and waits < TRIAGE_WAITS:
            return {**wait_triage(result), "triage_waits": waits + 1}
        if not quiet(row):
            return result
        route, reaction = "memory", "no_action"
        outcome = f"не уверен, {context.outcome(first.reason) or 'действий не видно'}"
    elif second and second.reaction == "security_alert":
        return {**result, "question": THREAT}
    else:
        return result
    return {**result, "route": route, "review": False, "question": None, "save": True, "outcome": outcome,
            "low_confidence": True, "_dispatcher": {**audit, "reaction": reaction}}


def recheck_quiet(result: Row, fresh: Row) -> Row:
    """The input is being closed on a doubt, but its triage has changed since the models were asked."""
    if not result.get("low_confidence") or result.get("route") != "memory" or quiet(fresh):
        return result
    if fresh.get("status") in UNTRIAGED:
        return wait_triage(result)
    kept = {key: value for key, value in result.items() if key not in ("low_confidence", "outcome")}
    return {**kept, "review": True, "_dispatcher": {**(result.get("_dispatcher") or {}), "reaction": "needs_owner"}}
