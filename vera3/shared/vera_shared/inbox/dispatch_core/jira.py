"""Inputs whose text names IT STEP or SinOS. The word is a hint: the model decides whether this is work for Jira."""
from __future__ import annotations

from vera_shared.inbox.contracts import Row
from vera_shared.inbox.dispatch_core.decide import Decision
from vera_shared.inbox.policy import ProjectChoice
from vera_shared.inbox.routing import JIRA_ONLY, LOW_CONFIDENCE, NO_TEXT, SECOND_OUTAGE
from vera_shared.inbox.work_hints import names_work

UNSURE = (LOW_CONFIDENCE, SECOND_OUTAGE)


def guessed(choice: ProjectChoice) -> bool:
    """Only words point to the work project, no account, chat or answer of the owner confirms it."""
    return choice.reason == "matched" and choice.project in JIRA_ONLY


def apply(result: Row, row: Row, choice: ProjectChoice, decision: Decision) -> Row:
    """Work named in the text gets no card and no question. A threat in it still alarms the owner.

    Only another project named by the model makes it personal: a chat or the first triage may bring a wrong one."""
    if row.get("owner_answer") or not names_work(row):
        return result
    verdict, by = decision.verdict, decision.decided_by
    unsure = by in (*UNSURE, NO_TEXT)
    hinted = choice.project if choice.project in JIRA_ONLY else "itstep"
    project = verdict.project if verdict and verdict.project else hinted
    if project not in JIRA_ONLY:
        return {**result, "project": project} if guessed(choice) else result
    audit = result["_dispatcher"]
    reaction = None if audit["reaction"] in ("needs_owner", "to_finance") else audit["reaction"]
    return {**result, "route": "work", "project": project, "review": False, "question": None, "linked": None,
            "own": False, "outcome": "", "_dispatcher": {**audit, "reaction": reaction},
            **({"low_confidence": True} if unsure else {})}
