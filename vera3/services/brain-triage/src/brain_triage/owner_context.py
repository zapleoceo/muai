"""Личный контекст разбора: имена близких и рабочие адреса живут в базе, не в коде.

Репозиторий открытый, поэтому в `prompts.py` стоит общий текст, а точные
значения владельца лежат в `console_studio_items` (kind=`triage_owner`,
id=`context`), body `{"context": …, "family": …}`. Промпт собирается из них
в тех же местах, где раньше стояли константы, — с теми же значениями он
совпадает с прежним побайтно. Читается на каждый вызов: правка действует без
выката. Записи нет — общий текст; запись испорчена — ошибка, а не тихая
подмена разбора.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow

log = logging.getLogger(__name__)

KIND = "triage_owner"
KEY = "context"
MAX_CHARS = 2000
_warned = False


@dataclass(frozen=True)
class OwnerContext:
    context: str
    family: str


def parse_owner_context(body: object) -> OwnerContext:
    """Тело записи → контекст. Пустое, длинное или чужой формы — ValueError."""
    if not isinstance(body, dict):
        raise ValueError("triage owner context must be an object")
    values = [body.get("context"), body.get("family")]
    if not all(isinstance(v, str) and v.strip() and len(v) <= MAX_CHARS and "\0" not in v for v in values):
        raise ValueError("triage owner context needs non-empty 'context' and 'family'")
    return OwnerContext(context=values[0], family=values[1])


async def load_owner_context() -> OwnerContext | None:
    async with get_session() as s:
        row = await s.get(ConsoleStudioItemRow, (KIND, KEY))
    if row is None:
        global _warned
        if not _warned:
            _warned = True
            log.warning("triage owner context is not set; using the generic prompt")
        return None
    return parse_owner_context(row.body)


async def save_owner_context(owner: OwnerContext) -> None:
    """Записать значения владельца (скрипт `scripts/triage_owner_context.py`)."""
    body = {"context": owner.context, "family": owner.family}
    parse_owner_context(body)
    async with get_session() as s:
        row = await s.get(ConsoleStudioItemRow, (KIND, KEY))
        if row is None:
            s.add(ConsoleStudioItemRow(kind=KIND, id=KEY, body=body))
        else:
            row.body = body
