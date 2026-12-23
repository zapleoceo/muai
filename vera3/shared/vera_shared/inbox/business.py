"""Ordinary messages of a business project stay in the project. The owner's personal Financier never gets them."""
from __future__ import annotations

from typing import Any

from vera_shared.inbox.policy import ProjectChoice, named_project
from vera_shared.projects.rules import is_owner

BUSINESS_PROJECTS = frozenset({"veranda"})
RULE = "business_report"
REASON = "Сообщение проекта сохранено как информация. В личные финансы не передаётся"
PROBLEM_QUESTION = "В проекте сообщили о проблеме. Что сделать?"
_MESSAGES = frozenset({"telegram", "whatsapp", "instagram", "slack", "gmail"})
Row = dict[str, Any]


def _business(row: Row, choice: ProjectChoice) -> bool:
    """A verified project only: a project guessed from words keeps the usual route."""
    return bool(choice.reason == "verified" and choice.project in BUSINESS_PROJECTS
                and row.get("source") in _MESSAGES)


def _from_owner(row: Row, choice: ProjectChoice) -> bool:
    meta = row.get("meta") or {}
    # An answer that only names the project is not an instruction about money.
    answer = str(row.get("owner_answer") or "")
    instructed = bool(answer) and named_project(answer)[0] != choice.project
    return bool(instructed or row.get("nature") == "my_intent" or is_owner(meta.get("sender_id"))
                or meta.get("author_role") == "self" or meta.get("from_me")
                or meta.get("direction") in ("sent", "outgoing"))


def _problem(row: Row) -> bool:
    return any(isinstance(s, dict) and s.get("type") in {"anomaly", "security_alert"}
               for s in (row.get("triage") or {}).get("signals") or [])


def is_report(row: Row, choice: ProjectChoice | None) -> bool:
    return choice is not None and _business(row, choice) and not _from_owner(row, choice) and not _problem(row)


def keep_in_project(row: Row, result: Row) -> None:
    """Replace a "to finance" decision. A report is saved, a reported problem goes to the usual question."""
    choice = row.get("_project_choice")
    if not choice or not _business(row, choice) or _from_owner(row, choice):
        return
    change: Row
    if _problem(row):
        change, reaction = {"review": True, "question": PROBLEM_QUESTION}, "needs_owner"
    else:
        change, reaction = {"review": False, "question": None, "project_rule": RULE}, "no_action"
    result.update(route="memory", project=choice.project, linked=None, own=False, **change)
    if audit := result.get("_dispatcher"):
        result["_dispatcher"] = {**audit, "reaction": reaction}
