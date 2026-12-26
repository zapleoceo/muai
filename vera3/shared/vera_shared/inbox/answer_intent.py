"""Recognize an owner's answer that explicitly closes an inbox input without a task.

The check is deliberately strict. Anything that is not a plain "information only" reply
(a negation, a second clause, an instruction verb, an amount, a date or a deadline) is unclear.
"""
from __future__ import annotations

import re
import unicodedata

from vera_shared.inbox.policy import ALIASES, KNOWN

MAX_LENGTH = 300
_REASON = "По ответу {}: без задачи, сохранено в памяти."
NO_TASK_REASON = _REASON.format("владельца")

_W = r"(?<!\w)"
_E = r"(?!\w)"
_NO_TASK = re.compile(_W + r"(?:" + "|".join((
    r"без (?:задачи|задач|поручения|поручений|карточки|действий|действия|реакции)",
    r"(?:это )?не (?:задача|поручение)",
    r"(?:задачи|задач|поручения) нет",
    r"(?:задача|карточка|поручение) не нужн[аоы]",
    r"для (?:информации|сведения)",
    r"(?:принято )?к сведению",
    r"(?:(?:просто|только) )?(?:информация|инфо|информационное)",
    r"ничего не (?:делать|делай|нужно|надо|требуется|предпринимать)",
    r"(?:делать ничего|ничего делать) не (?:нужно|надо)",
    r"действий не (?:нужно|надо|требуется)",
    r"в (?:память|памяти|архив)",
)) + r")" + _E)
_NEGATED = re.compile(r"(?:^|\s)(?:не|нет|ни)\s*$")
# Everything except letters, spaces and plain punctuation: currency, percent, emoji, links.
_FOREIGN = re.compile(r"[^\w\s.,!;:()«»\"'—–-]|\d|_")
_FILLER = frozenset({
    "это", "эта", "этот", "просто", "только", "лишь", "всего", "и", "да", "ок", "ok", "окей",
    "спасибо", "сообщение", "письмо", "уведомление", "пусть", "будет", "оставь", "оставить",
    "сохрани", "сохранить", "запомни", "запиши", "записать", "по", "от", "из", "про", "для",
    "проект", "проекта", "проекту", "тут", "здесь",
    "веранды", "веранде", "веранду", "веры", "офиса", "семьи",
})
_PROJECTS = frozenset(name for name in (*KNOWN, *ALIASES, *ALIASES.values()) if " " not in name)


def no_task_reason(agent: str | None) -> str:
    """Receipt reason for an input closed by such an answer, with its author. Never contains the answer itself."""
    return _REASON.format(f"агента {agent}") if agent else NO_TASK_REASON


def is_no_task_answer(text: object) -> bool:
    """True only for an explicit "no task, keep as information" answer. Pure, no I/O."""
    if not isinstance(text, str):
        return False
    value = " ".join(unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").split())
    if not value or len(value) > MAX_LENGTH or _FOREIGN.search(value):
        return False
    matches = list(_NO_TASK.finditer(value))
    if not matches or any(_NEGATED.search(value[:m.start()]) for m in matches):
        return False
    rest = _NO_TASK.sub(" ", value)
    return all(word in _FILLER or word in _PROJECTS for word in re.findall(r"[^\W\d_]+", rest))
