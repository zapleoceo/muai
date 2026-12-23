"""Pure decisions of the PM role: who answers an executor's question and what the model is asked.

Nothing here reads the database or calls a model. The engine contract is in `department.roles`.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, NamedTuple

from vera_shared.llm.prompt_json import prompt_json
from vera_shared.office import pm_engine
from vera_shared.redact_view import redact_view
from vera_shared.room.questions import MAX_ANSWER_CHARS
from vera_shared.voice_help.policy import AGENT as VOICE

from dashboard.console import pm_brief
from dashboard.console.department.roles import Request
from dashboard.console.pm_consent import (
    asks_approval,
    needs_owner,
    question_needs_owner,
)

# Who has the question. PRIVATE is Duet or DOT, see room.personal.
PM, PRIVATE, OWNER = pm_engine.WITH_PM, pm_engine.WITH_PRIVATE, pm_engine.WITH_OWNER
TEMPERATURE = 0.1

_QUESTION = (
    "Исполнитель карточки задал вопрос. Верни объект JSON с полями kind, fact, basis.\n"
    "kind: fact — на вопрос полностью отвечает одна справка из списка facts; dispute — спор исполнителей или ОТК; "
    "personal — личное дело владельца или его близких; owner — нужно решение владельца: деньги, доступы, "
    "сообщение другим людям, необратимое действие, выбор цели или подходящей справки нет.\n"
    "fact — id этой справки, только при kind=fact. Своего ответа не пиши. "
    "basis — почему отвечать должен другой.")
# The owner marks a line of the project rules that PM may repeat to an executor. Nothing else is ever an answer.
_FACT = re.compile(r"[ \t]*(?:[-*•][ \t]*)?справка pm:[ \t]*(\S.*)", re.I)
_REFS = ("url", "event", "chunk", "source")
_PR = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/(\d{1,9})(?:[/?#].*)?")


class Verdict(NamedTuple):
    """The question goes to Duet and DOT in any case."""
    owner_only: bool  # the model names the owner: a reason for them to check, not a proof
    text: str  # a hint for the executor, the question stays open
    basis: str


def first_responder(card: dict, question: str, asked_by: str, *, work: bool, private: bool,
                    owner_wait: bool) -> str:
    """Known without a model. Only a plain project question reaches the PM model.

    work: the card belongs to the work contour, whose data stays out of Office.
    private: the card has the «личное» mark.
    owner_wait: the executor has named the owner as the one who decides. Alone it proves nothing.

    A word about money or access only keeps the question from the model. Duet and DOT read it first, and
    `agent_answer` does not let them decide such a matter for the owner.
    """
    if asked_by == VOICE or work or asks_approval(question, named=owner_wait):
        return OWNER
    ours = private or owner_wait or question_needs_owner(question, card.get("title"), card.get("next_action"))
    return PRIVATE if ours else PM


def brief_request(row: dict, prompt: str, basis: dict) -> Request:
    """`basis` holds the versions of the rules. Apply compares it and asks again if they changed.

    Unlike the old queue it sends nothing about other cards."""
    return Request(pm_brief.messages(row, prompt, []), {"temperature": TEMPERATURE}, {"basis": basis})


def _pointer(ref: object) -> dict[str, Any]:
    """The kind of a link and the number of a PR. Its address and excerpt may hold a private text."""
    data = ref if isinstance(ref, dict) else {}
    kind = data["kind"] if data.get("kind") in _REFS else "other"
    number = _PR.fullmatch(str(data.get("ref") or ""))
    return {"kind": kind, "pr": int(number[1])} if number else {"kind": kind}


def facts_of(rules: str) -> dict[str, str]:
    """The lines of the project rules the owner has marked for PM. A line on an owner's topic is not offered."""
    lines = (found[1].strip() for line in rules.splitlines() if (found := _FACT.fullmatch(line)))
    return {hashlib.sha256(line.encode()).hexdigest()[:12]: line for line in lines
            if len(line) <= MAX_ANSWER_CHARS and not needs_owner(line) and redact_view(line) == line}


def question_request(card: dict, question: str, prompt: str, facts: dict[str, str], basis: dict) -> Request:
    """Only the question that passed `first_responder`. Earlier ones and their answers may be private.

    `basis` holds the versions of the rules. A changed rule sends the question on without a hint."""
    data: dict[str, Any] = {k: card.get(k) for k in ("project", "task_id", "title")}
    data["refs"] = [_pointer(ref) for ref in card.get("refs") or ()]
    data["question"] = question
    data["facts"] = [{"id": key, "text": text} for key, text in facts.items()]
    return Request([{"role": "system", "content": _QUESTION + "\n" + prompt},
                    {"role": "user", "content": redact_view(prompt_json(data))}],
                   {"temperature": TEMPERATURE}, {"basis": basis})


def question_verdict(answer: str, facts: dict[str, str]) -> Verdict:
    """Where the question goes next. PM never closes it: the model may pick a fact that does not fit.

    The text is a line of the owner, never the words of the model."""
    try:
        data = json.loads(answer)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return Verdict(False, "", "Ответ PM не разобран")
    kind, fact, basis = (value.strip() if isinstance(value := data.get(key), str) else ""
                         for key in ("kind", "fact", "basis"))
    basis = redact_view(basis)
    if kind == "fact":
        return Verdict(False, facts.get(fact, ""), "справка из правил проекта" if fact in facts else
                       "Такой справки в правилах проекта нет")
    return Verdict(kind == "owner", "", basis or "PM не дал ответа")
