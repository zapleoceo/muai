"""Тест-набор «агент без контекста»: строки `N. [event_id | source/category] вопрос`."""
from __future__ import annotations

import re
from dataclasses import dataclass

_LINE = re.compile(r"^\s*(\d+)\.\s*\[\s*(\d+)\s*\|\s*([^\]]+?)\s*\]\s*(\S.*?)\s*$")


@dataclass(frozen=True)
class Question:
    num: int
    gold_id: int
    kind: str
    text: str


class SetFormatError(ValueError):
    """Файл не похож на тест-набор: нет вопросов или номер повторяется."""


def parse_testset(markdown: str) -> list[Question]:
    found: list[Question] = []
    seen: set[int] = set()
    for line in markdown.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        num = int(m.group(1))
        if num in seen:
            raise SetFormatError(f"question number {num} repeats")
        seen.add(num)
        found.append(Question(num, int(m.group(2)), m.group(3), m.group(4)))
    if not found:
        raise SetFormatError("no lines of the form 'N. [event_id | source/category] question'")
    return found


def select(questions: list[Question], only: str | None, limit: int | None) -> list[Question]:
    picked = questions
    if only:
        wanted = {int(x) for x in only.split(",") if x.strip()}
        picked = [q for q in picked if q.num in wanted]
    return picked[:limit] if limit else picked
