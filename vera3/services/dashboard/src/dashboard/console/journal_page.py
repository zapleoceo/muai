"""Paging of the Office journal: one order for records that come from two tables."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, NamedTuple

from fastapi import HTTPException
from sqlalchemy import ColumnElement, and_, false, or_, true

_CURSOR = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6})\|(task|inbox)\|(\d{1,18})\|(\d{1,9})")


class JournalKey(NamedTuple):
    """Position of a record in the merged journal. The newest record has the greatest key."""
    at: datetime
    source: str
    id: int
    n: int = 0

    def token(self) -> str:
        return f"{self.at.isoformat(timespec='microseconds')}|{self.source}|{self.id}|{self.n}"


def read_cursor(value: str) -> JournalKey | None:
    if not value:
        return None
    match = _CURSOR.fullmatch(value)
    try:
        if match:
            return JournalKey(datetime.fromisoformat(match[1]), match[2], int(match[3]), int(match[4]))
    except ValueError:
        pass  # правильный вид, но такой даты нет
    raise HTTPException(422, "Некорректная страница журнала")


def older_than(before: JournalKey | None, at: Any, source: str, ids: tuple[Any, ...]) -> ColumnElement[bool]:
    """SQL condition: a record of `source` stands after the cursor."""
    if before is None:
        return true()
    if source != before.source:
        return at <= before.at if source < before.source else at < before.at
    tail, same = false(), true()
    for column, value in zip(ids, before[2:], strict=False):
        tail, same = or_(tail, and_(same, column < value)), and_(same, column == value)
    return or_(at < before.at, and_(at == before.at, tail))
