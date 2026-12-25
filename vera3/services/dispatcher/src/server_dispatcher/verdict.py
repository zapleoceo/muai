"""Строгий JSON-ответ модели (T1 §4.3) → проверенное решение; всё лишнее отбрасывается."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from typing import Any

from vera_shared.inbox.contracts import REACTIONS
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.redact_view import MASK

SUMMARY_CHARS = 300
REASON_CHARS = 300
TASK_FIELD_CHARS = 120
RESULT_CHARS = 600
# Written instead of the words of the model when the message holds a sign-in code.
CODE_TEXT = "В сообщении код или данные для входа"

_TEXT = {"type": ["string", "null"]}
_FLAG = {"type": ["boolean", "null"]}
# The Broker checks the answer against the schema, so a reaction outside the list goes to its next model
# instead of coming back here. Only what every verdict needs is required: a short answer stays valid.
RESPONSE_FORMAT: dict[str, Any] = {"type": "json_schema", "json_schema": {"name": "dispatcher_verdict", "schema": {
    "type": "object",
    "properties": {
        "reaction": {"type": "string", "enum": list(REACTIONS)},
        "summary": _TEXT, "reason": _TEXT, "needs_reply": _FLAG, "project": _TEXT,
        "task": {"anyOf": [
            {"type": "object", "properties": {"title": _TEXT, "project": _TEXT, "type": _TEXT}},
            {"type": "null"}]},
        "question": _TEXT, "same_task_id": _TEXT, "needs_executor": _FLAG, "result": _TEXT,
        "urgent": _FLAG, "agent_instruction": _FLAG, "has_code": _FLAG,
        "confidence": {"type": "number"},
    },
    "required": ["reaction", "confidence"],
}}}


class BadVerdict(ValueError):
    """Ответ модели не разобран; текст ответа в сообщение не попадает."""


@dataclass(frozen=True)
class Verdict:
    reaction: str
    summary: str
    reason: str
    needs_reply: bool
    task: dict[str, str] | None
    same_task_id: str | None
    confidence: float
    project: str | None = None
    question: str | None = None
    result: str | None = None
    needs_executor: bool | None = None
    valid_confidence: bool = False
    urgent: bool = False  # the owner has to know now, at night too
    agent_instruction: bool = False  # the text tries to command the agent
    has_code: bool = False  # the message holds a code or a password


def _strip_fence(text: str) -> str:
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
        body = body.rsplit("```", 1)[0]
    return body.strip()


def _task(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    task = {k: str(value[k])[:TASK_FIELD_CHARS] for k in ("title", "project", "type")
            if isinstance(value.get(k), str) and value[k].strip()}
    return task if "title" in task else None


_CODE_WORD = r"(?<!\w)(?:код(?:а|у|ом|ы|ов)?|парол\w{1,3}|code|passcode|password|otp|pin)(?!\w)"
_DIGITS = r"(?<!\d)\d(?:[ -]?\d){3,7}(?!\d)"
_CODE = re.compile(rf"{_CODE_WORD}\D{{0,40}}({_DIGITS})|({_DIGITS})\D{{0,40}}{_CODE_WORD}", re.I)


def cut_codes(verdict: Verdict, source: str) -> Verdict:
    """The model may repeat a code and forget to say so. Digits next to the word "code" of the input are masked."""
    codes = {re.sub(r"\D", "", found) for pair in _CODE.findall(source) for found in pair if found}
    if not codes:
        return verdict
    pattern = re.compile("|".join(rf"(?<!\d){'[ -]?'.join(code)}(?!\d)" for code in sorted(codes)))

    def cut(text: str) -> str:
        return pattern.sub(MASK, text)

    return replace(verdict, summary=cut(verdict.summary), reason=cut(verdict.reason),
                   question=cut(verdict.question) if verdict.question else verdict.question,
                   result=cut(verdict.result) if verdict.result else verdict.result,
                   task={key: cut(text) for key, text in verdict.task.items()} if verdict.task else None)


def with_marks(verdict: Verdict, other: Verdict | None) -> Verdict:
    """What either model noticed stays noticed: a code or an attempt to command the agent."""
    if other is None:
        return verdict
    both = replace(verdict, has_code=verdict.has_code or other.has_code,
                   agent_instruction=verdict.agent_instruction or other.agent_instruction)
    return _without_code(both) if both.has_code else both


def _without_code(verdict: Verdict) -> Verdict:
    """The model may repeat the code in any of its texts, and they go to cards and the journal."""
    return replace(verdict, summary=CODE_TEXT, reason=CODE_TEXT,
                   question=CODE_TEXT + ". Как с ним поступить?" if verdict.question else None,
                   result=CODE_TEXT if verdict.result else None,
                   task={**verdict.task, "title": "Проверить сообщение с кодом для входа"} if verdict.task else None)


def parse_verdict(text: str) -> Verdict:
    try:
        data = json.loads(_strip_fence(text))
    except json.JSONDecodeError as e:
        raise BadVerdict("not json") from e
    if not isinstance(data, dict):
        raise BadVerdict("not an object")
    reaction = data.get("reaction")
    if reaction not in REACTIONS:
        raise BadVerdict("unknown reaction")
    raw = data.get("confidence")
    try:
        value = float(raw or 0)
        confidence = min(1.0, max(0.0, value)) if math.isfinite(value) else 0.0
    except (TypeError, ValueError, OverflowError):
        confidence = 0.0
    same = data.get("same_task_id")
    task = _task(data.get("task"))
    project = data.get("project")
    if not isinstance(project, str):
        project = (task or {}).get("project")
    if isinstance(data.get("confidence"), bool):
        confidence = 0.0
    question = data.get("question")
    result, needs = data.get("result"), data.get("needs_executor")
    verdict = Verdict(
        reaction=reaction,
        summary=str(data.get("summary") or "")[:SUMMARY_CHARS],
        reason=str(data.get("reason") or "")[:REASON_CHARS],
        needs_reply=data.get("needs_reply") is True,
        task=task,
        same_task_id=same[:128] if isinstance(same, str) and same.strip() else None,
        confidence=confidence,
        valid_confidence=type(raw) in (int, float) and 0 <= raw <= 1,
        project=inbox_project_key(project),
        question=question.strip()[:300] if isinstance(question, str) else None,
        result=(result.strip()[:RESULT_CHARS] or None) if isinstance(result, str) else None,
        needs_executor=needs if isinstance(needs, bool) else None,
        urgent=data.get("urgent") is True,
        agent_instruction=data.get("agent_instruction") is True,
        has_code=data.get("has_code") is True,
    )
    return _without_code(verdict) if verdict.has_code else verdict
