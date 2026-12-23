"""Pure decisions of the PM role: who answers an executor's question and what the model is asked.

Nothing here reads the database or calls a model. The engine contract is in `department.roles`.
"""
from __future__ import annotations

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
from dashboard.console.pm_consent import needs_owner, question_needs_owner

# Who has the question. PRIVATE is Duet or DOT, see room.personal.
PM, PRIVATE, OWNER = pm_engine.WITH_PM, pm_engine.WITH_PRIVATE, pm_engine.WITH_OWNER
TEMPERATURE = 0.1

_QUESTION = (
    "Исполнитель карточки задал вопрос. Верни объект JSON с полями kind, answer, basis.\n"
    "kind: work — рабочий вопрос, на который ты отвечаешь сам; dispute — спор исполнителей или ОТК; "
    "personal — личное дело владельца или его близких; owner — нужно решение владельца: деньги, доступы, "
    "сообщение другим людям, необратимое действие, выбор цели.\n"
    "answer — готовый ответ исполнителю, только при kind=work. "
    "basis — на чём основан ответ или почему отвечать должен другой.")
_REFS = ("url", "event", "chunk", "source")
_PR = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/(\d{1,9})(?:[/?#].*)?")
_NEXT = {"dispute": PRIVATE, "personal": PRIVATE, "owner": OWNER}


class Verdict(NamedTuple):
    to: str  # PM: `text` is the answer. Otherwise the question goes on to PRIVATE or OWNER with `basis`.
    text: str
    basis: str


def first_responder(card: dict, question: str, asked_by: str, *, work: bool, private: bool,
                    owner_wait: bool) -> str:
    """Known without a model. Only a plain project question reaches the PM model.

    work: the card belongs to the work contour, whose data stays out of Office.
    private: the card has the «личное» mark.
    owner_wait: the executor has already named the owner as the one who decides.
    """
    if (asked_by == VOICE or work or owner_wait
            or question_needs_owner(question, card.get("title"), card.get("next_action"))):
        return OWNER
    return PRIVATE if private else PM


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


def question_request(card: dict, question: str, earlier: list[dict], prompt: str) -> Request:
    """`earlier` holds the previous questions of this card only, in the form of `question_view.question_dict`."""
    data: dict[str, Any] = {k: card.get(k) for k in ("project", "task_id", "title", "next_action")}
    data["refs"] = [_pointer(ref) for ref in card.get("refs") or ()]
    data["earlier"] = [{"question": q["question"], "answers": [a["text"] for a in q["answers"]]} for q in earlier]
    data["question"] = question
    return Request([{"role": "system", "content": _QUESTION + "\n" + prompt},
                    {"role": "user", "content": redact_view(prompt_json(data))}],
                   {"temperature": TEMPERATURE})


def question_verdict(answer: str) -> Verdict:
    """Any doubt passes the question to the owner: an unreadable reply, a missing field, an owner's topic in it."""
    try:
        data = json.loads(answer)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return Verdict(OWNER, "", "Ответ PM не разобран")
    kind, text, basis = (value.strip() if isinstance(value := data.get(key), str) else ""
                         for key in ("kind", "answer", "basis"))
    basis = redact_view(basis)
    if needs_owner(text, basis):
        return Verdict(OWNER, "", basis or "В ответе PM решение владельца")
    if kind == "work" and text and len(text := redact_view(text)) <= MAX_ANSWER_CHARS:
        return Verdict(PM, text, basis)
    return Verdict(_NEXT.get(kind, OWNER), "", basis or "PM не дал ответа")
