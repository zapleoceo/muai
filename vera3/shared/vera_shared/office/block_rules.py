"""How PM lifts a block: the lines of the project rules and the answers PM has already got to its questions.

A line is plain text in the rules of the project. An answer is kept beside them as data, with its version and source.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.event_wait import says_wait
from vera_shared.office.pm_consent import names_owner_matter
from vera_shared.office.question_route import jira_only
from vera_shared.redact_view import redact_view
from vera_shared.room.personal import is_personal
from vera_shared.timeutil import utc_naive_now

CASE = "pm_block_case"
ASKED, KNOWN = "asked", "known"
RECENT = 40  # the newest answers of a project that one request carries
_LINE = re.compile(r"[ \t]*(?:[-*•][ \t]*)?блокировка pm:[ \t]*(\S.*)", re.I)


class Rule(NamedTuple):
    text: str
    source: str
    version: str


def of_rules(rules: str) -> dict[str, Rule]:
    lines = (found[1].strip() for line in rules.splitlines() if (found := _LINE.fullmatch(line)))
    marked = ((hashlib.sha256(line.encode()).hexdigest()[:12], line) for line in lines)
    return {f"rule-{key}": Rule(line, "правила проекта", key) for key, line in marked
            if not names_owner_matter(line) and redact_view(line) == line}


async def of_cases(db: AsyncSession, task: Task) -> dict[str, Rule]:
    """An answer given on this very card is not a rule for it: the card is blocked again after it."""
    rows = list(await db.scalars(select(Item).where(
        Item.kind == CASE, Item.body["project"].as_string() == inbox_project_key(task.project),
        Item.body["task_id"].as_string() != task.task_id,
        Item.body["state"].as_string() == KNOWN).order_by(Item.body["at"].as_string().desc()).limit(RECENT)))
    # A card can become personal or move to Jira after the answer. Then its text does not leave it.
    cards = await db.scalars(select(Task).where(
        Task.room == task.room, Task.task_id.in_({row.body["task_id"] for row in rows})))
    closed = {card.task_id for card in cards if is_personal(card) or jira_only(card)}
    return {f"case-{row.id}": Rule(f"{row.body['reason']} → {row.body['question']} Ответ: {row.body['method']}",
                                   f"ответ на вопрос №{row.id}", str(row.body["version"]))
            for row in rows if row.body["task_id"] not in closed}


def asked(db: AsyncSession, task: Task, qid: int, reason: str) -> None:
    """Remember what the question is about, so that the answer can become a rule."""
    db.add(Item(kind=CASE, id=str(qid), body={
        "id": str(qid), "state": ASKED, "project": inbox_project_key(task.project), "task_id": task.task_id,
        "reason": redact_view(reason), "at": utc_naive_now().isoformat(timespec="seconds")}))


async def learn(db: AsyncSession, task: Task, question: Question, text: str) -> bool:
    """Any answer to a question of PM is a rule. Consent to rights or an irreversible step and a wait are for one case."""
    case = await db.get(Item, (CASE, str(question.qid)), with_for_update=True, populate_existing=True)
    if case is None or is_personal(task):
        return False
    body: dict[str, Any] = case.body
    reusable = (not names_owner_matter(text, body["reason"], question.question) and redact_view(text) == text
                and not says_wait(text, released=True))
    case.body = {**body, "state": KNOWN if reusable else ASKED, "method": text if reusable else None,
                 "question": question.question,  # a short "yes" means nothing without it
                 "version": int(body.get("version") or 0) + 1, "source": f"question:{question.qid}",
                 "at": utc_naive_now().isoformat(timespec="seconds")}
    return reusable
