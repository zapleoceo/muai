"""Общая часть поиска дублей по одному идентификатору: рабочий email и @username.

Поиск идёт в два шага, чтобы память и число строк зависели от числа дублей, а не от размера графа:

1. База группирует ключи (`GROUP BY` + `HAVING`) и отдаёт только номера сущностей из групп
   (`colliding_ids`). Ключ в SQL — `sql_normalized`: та же нормализация, что в Python, но грубее
   или равна ей, поэтому ни одна настоящая группа здесь не теряется.
2. Python читает подробности только этих сущностей, считает точный ключ и группирует заново
   (`collect_groups`). Лишнее, что пропустил грубый ключ, здесь отсеивается.

Только ORM и обычные функции (`lower`, `trim`, `replace`), без `string_agg` и операторов JSON
конкретной базы: тесты идут на SQLite, прод — Postgres.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

# Пробелы, которые Python `str.strip()` снимает, а SQL `trim()` нет. Внутри строки они тоже
# становятся пробелом: ключ от этого только грубее, точный ключ сверяется на шаге 2.
_SPACES = ("\t", "\n", "\r", "\v", "\f", "\xa0")
# Номеров в одном `IN (...)`: asyncpg и SQLite ограничивают число параметров запроса.
CHUNK = 500


def sql_normalized(value: ColumnElement) -> ColumnElement[str]:
    """SQL-ключ: регистр и пробелы по краям не разводят пару (`str.strip().lower()` в Python)."""
    for space in _SPACES:
        value = func.replace(value, space, " ")
    return func.lower(func.trim(value))


async def colliding_ids(session: AsyncSession, keyed: Select, min_group: int) -> list[int]:
    """Номера сущностей, чей ключ встречается не меньше `min_group` раз, по возрастанию.

    `keyed` — выборка двух столбцов: номер сущности и ключ (подписанный `label`), по строке
    на сущность. Пустые ключи `keyed` отсекает сам.
    """
    rows = keyed.cte("keyed")
    entity_id, key = rows.c
    # Без `correlate(None)` подзапрос сросся бы с внешним `keyed` и потерял свой FROM.
    shared = select(key).group_by(key).having(func.count() >= min_group).correlate(None)
    return list((await session.execute(
        select(entity_id).where(key.in_(shared)).order_by(entity_id)
    )).scalars().all())


def chunked(ids: list[int], size: int = CHUNK) -> Iterator[list[int]]:
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def collect_groups(keyed: Iterable[tuple[str, dict]], field: str,
                   min_group: int) -> list[dict]:
    """`(точный ключ, кандидат)` → группы `{field: ключ, candidates, size}`.

    Пустой ключ пропускается. Кандидаты и группы идут в порядке входа, затем группы
    устойчиво сортируются по убыванию размера.
    """
    groups: dict[str, list[dict]] = {}
    for key, member in keyed:
        if key:
            groups.setdefault(key, []).append(member)
    out = [{field: key, "candidates": members, "size": len(members)}
           for key, members in groups.items() if len(members) >= min_group]
    out.sort(key=lambda g: -g["size"])
    return out
