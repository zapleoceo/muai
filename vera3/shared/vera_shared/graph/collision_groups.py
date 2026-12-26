"""Общая часть поиска дублей по одному идентификатору: рабочий email и @username.

Поиск идёт в два шага, чтобы память и число строк зависели от числа дублей, а не от размера графа:

1. База группирует ключи (`GROUP BY` + `HAVING`) и отдаёт только номера сущностей из групп
   (`colliding_ids`). Ключ в SQL — `sql_normalized`. Для ключей из ASCII он на любой базе равен
   ключу Python. Регистр остальных сводит не каждая база, поэтому такую группу автомат не сливает
   (`complete_on_any_database`).
2. Python читает подробности только этих сущностей, считает точный ключ и группирует заново
   (`collect_groups`). Лишнее, что пропустил грубый ключ, здесь отсеивается.

Только ORM и обычные функции (`lower`, `trim`, `replace`), без `string_agg` и операторов JSON
конкретной базы: тесты идут на SQLite, прод — Postgres.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

# Всё, что снимает `str.strip()`: SQL `trim()` без списка убирает только обычный пробел.
# Полноту списка сверяет с Python `test_collision_parity.py`.
STRIPPED = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
# Знак кельвина: единственный символ вне ASCII, чья строчная форма в Python лежит в ASCII.
KELVIN = "\u212a"
# Номеров в одном `IN (...)`: asyncpg и SQLite ограничивают число параметров запроса.
CHUNK = 500


def sql_normalized(value: ColumnElement) -> ColumnElement[str]:
    """SQL-ключ: регистр и пробелы по краям не разводят пару (`str.strip().lower()` в Python)."""
    return func.lower(func.replace(func.trim(value, STRIPPED), KELVIN, "k"))


def complete_on_any_database(key: str) -> bool:
    """Группа с этим точным ключом заведомо полная, и пару можно сливать без человека.

    `lower()` в SQLite и в Postgres с локалью `C` меняет регистр только латиницы: из тройки с
    нелатинским ключом база может вернуть двоих, и неполная группа выглядела бы парой.
    """
    return key.isascii()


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
