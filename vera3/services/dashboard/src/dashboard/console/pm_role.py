"""Pure decisions of the PM role: who answers an executor's question and which cards the old PM still finishes.

Nothing here reads the database or calls a model. The engine contract is in `department.roles`.
"""
from __future__ import annotations

import json
from typing import Any, NamedTuple

from vera_shared.llm.prompt_json import prompt_json
from vera_shared.office import pm_models
from vera_shared.redact_view import redact_view
from vera_shared.room.questions import MAX_ANSWER_CHARS
from vera_shared.voice_help.policy import AGENT as VOICE

from dashboard.console import pm_brief
from dashboard.console.department.roles import Request

PM = "pm"
PRIVATE = "private"  # Duet or DOT, see pm_models.private_recipient
OWNER = "owner"
TEMPERATURE = 0.1

_QUESTION = (
    "Исполнитель карточки задал вопрос. Верни объект JSON с полями kind, answer, basis.\n"
    "kind: work — рабочий вопрос, на который ты отвечаешь сам; dispute — спор исполнителей или ОТК; "
    "personal — личное дело владельца или его близких; owner — нужно решение владельца: деньги, доступы, "
    "сообщение другим людям, необратимое действие, выбор цели.\n"
    "answer — готовый ответ исполнителю, только при kind=work. "
    "basis — на чём основан ответ или почему отвечать должен другой.")
_NEXT = {"dispute": PRIVATE, "personal": PRIVATE, "owner": OWNER}


class Verdict(NamedTuple):
    to: str  # PM: `text` is the answer. Otherwise the question goes on to PRIVATE or OWNER with `basis`.
    text: str
    basis: str


def first_responder(project: str | None, asked_by: str) -> str:
    """Known without a model. A private card never reaches the PM model."""
    if asked_by == VOICE:
        return OWNER  # "Did you say this?" can only be confirmed by the owner.
    return PRIVATE if pm_models.private_project(project) else PM


def brief_request(row: dict, prompt: str, receipt: dict, related: list[dict]) -> Request:
    """`receipt` is the version of the project rules. Apply compares it and asks again if they changed."""
    return Request(pm_brief.messages(row, prompt, related), {"temperature": TEMPERATURE}, {"policy": receipt})


def question_request(card: dict, question: str, earlier: list[dict], prompt: str, receipt: dict) -> Request:
    """`earlier` holds the previous questions of the card in the form of `question_view.question_dict`."""
    data: dict[str, Any] = {k: card.get(k) for k in ("project", "task_id", "title", "next_action", "refs")}
    data["earlier"] = [{"question": q["question"], "answers": [a["text"] for a in q["answers"]]} for q in earlier]
    data["question"] = question
    return Request([{"role": "system", "content": _QUESTION + "\n" + prompt},
                    {"role": "user", "content": redact_view(prompt_json(data))}],
                   {"temperature": TEMPERATURE}, {"policy": receipt})


def question_verdict(answer: str) -> Verdict:
    """An unreadable or incomplete reply passes the question to the owner, as before the role existed."""
    try:
        data = json.loads(answer)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return Verdict(OWNER, "", "Ответ PM не разобран")
    kind, text, basis = (value.strip() if isinstance(value := data.get(key), str) else ""
                         for key in ("kind", "answer", "basis"))
    basis = redact_view(basis)
    if kind == "work" and text and len(text := redact_view(text)) <= MAX_ANSWER_CHARS:
        return Verdict(PM, text, basis)
    return Verdict(_NEXT.get(kind, OWNER), "", basis or "PM не дал ответа")


def old_pm_finishes(row: dict) -> bool:
    """A turn the old PM has reserved stays with it until the brief is ready. All other cards go to the role."""
    return bool(row.get("broker_key")) and not row.get("brief")
