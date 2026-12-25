"""Decisions that nobody was sure of. A failure of the machinery is never a question to the owner."""
from __future__ import annotations

from typing import Protocol

from vera_shared.inbox.routing import LOW_CONFIDENCE, NO_TEXT, OUTAGES, SECOND_OUTAGE
from vera_shared.inbox.wake import TRIAGE

from dashboard.console.inbox import context
from dashboard.console.inbox.handover import JIRA_ONLY
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.routing_gate import important

DOUBT_RECHECKS = 2


def recheck(ticket: Row, result: Row, *, fallback: bool) -> Row:
    """An outage says nothing about the input: look again later, `limits` ends the repeats.

    A doubt is asked again only while somebody stronger may still answer: the second model that was
    silent, or the service itself when this is its free `fallback`."""
    audit = result.get("_dispatcher") or {}
    by, doubts = audit.get("by"), ticket.get("doubts", 0)
    doubt = by == SECOND_OUTAGE or fallback and by in (LOW_CONFIDENCE, NO_TEXT)
    if by not in OUTAGES and not (doubt and doubts < DOUBT_RECHECKS):
        return result
    kept = {key: value for key, value in result.items() if key != "low_confidence"}
    return {**kept, "route": "fallback", "reaction": TRIAGE, "review": False, "question": None,
            **({"doubts": doubts + 1} if doubt else {}), "_dispatcher": {**audit, "reaction": None}}


class Verdict(Protocol):
    @property
    def reaction(self) -> str: ...

    @property
    def reason(self) -> str: ...


def settle(result: Row, row: Row, first: Verdict | None) -> Row:
    """An unsure verdict is applied, with a mark, where a mistake can be undone: nothing is deleted or sent.

    `first` is the verdict of the first model. The rest stays for the card of DOT and Duet."""
    audit = result.get("_dispatcher") or {}
    if first is None or audit.get("by") not in (LOW_CONFIDENCE, SECOND_OUTAGE) or first.reaction == "needs_owner":
        return result
    reaction = first.reaction
    if result.get("project") in JIRA_ONLY:
        # The Office opens no cards there, so the input is only shown.
        route, outcome = "work", ""
    elif reaction in ("no_action", "spam") and not row.get("owner_answer") and not important(row):
        route, reaction = "memory", "no_action"
        outcome = f"не уверен, {context.outcome(first.reason) or 'действий не видно'}"
    else:
        return result
    return {**result, "route": route, "review": False, "question": None, "save": True, "outcome": outcome,
            "low_confidence": True, "_dispatcher": {**audit, "reaction": reaction}}
