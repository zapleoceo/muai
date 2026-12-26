"""Чтение сущностей: поиск по имени/алиасу, точный резолв, сущность по id и
её связи в обе стороны."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.graph.search import _ESC, _like_pattern

CANDIDATES_LIMIT = 10
# Уровни совпадения по убыванию силы: точное имя, точный псевдоним
# (`entity_aliases.display_name`), целое слово имени, часть слова имени.
EXACT_NAME, EXACT_ALIAS, WHOLE_WORD, PART_OF_WORD = range(4)


@dataclass(frozen=True)
class NameMatch:
    """Итог `find_entity_by_name`: один победитель (`entity_id`) или тёзки.

    `candidates` непуст, только когда на лучшем уровне подошли несколько
    сущностей: тогда `entity_id` пуст, а вызывающий показывает список или
    просит уточнить. Не больше `CANDIDATES_LIMIT`, `truncated` — были ещё."""
    entity_id: int | None = None
    candidates: tuple[dict[str, Any], ...] = ()
    truncated: bool = False

    @property
    def ambiguous(self) -> bool:
        return bool(self.candidates)

    def ambiguity(self) -> dict[str, Any]:
        """Ответ «уточните» для API и MCP: номера и имена кандидатов."""
        return {"ambiguous": True, "candidates": [dict(c) for c in self.candidates],
                "candidates_truncated": self.truncated}


def _norm(value: str | None) -> str:
    return (value or "").strip().lower()


def _name_level(needle: str, name: str | None) -> int | None:
    hay = _norm(name)
    if hay == needle:
        return EXACT_NAME
    if re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", hay):
        return WHOLE_WORD
    return PART_OF_WORD if needle in hay else None


async def _rows(s: AsyncSession, needle: str,
                type: str | None) -> tuple[list[Any], list[Any]]:
    """(id, name) сущностей и (entity_id, name, display_name) алиасов.

    На Postgres отбор в SQL: `lower()` и экранированный LIKE, поэтому `%` и `_`
    в имени — обычные символы. `lower()` у SQLite знает только ASCII, кириллица
    в другом регистре там не нашлась бы: на ней (тестовая база) уровни
    считаются в Python по всем строкам. Слитые сущности удаляются слиянием
    (`graph/merge.py`), их имена в `merged_from` победителя здесь не ищутся."""
    names = select(EntityRow.id, EntityRow.name)
    aliases = (select(EntityAliasRow.entity_id, EntityRow.name, EntityAliasRow.display_name)
               .join(EntityRow, EntityRow.id == EntityAliasRow.entity_id)
               .where(EntityAliasRow.display_name.is_not(None)))
    if s.bind is not None and s.bind.dialect.name == "postgresql":
        names = names.where(func.lower(EntityRow.name).like(_like_pattern(needle), escape=_ESC))
        aliases = aliases.where(func.lower(func.trim(EntityAliasRow.display_name)) == needle)
    if type:
        names = names.where(EntityRow.type == type)
        aliases = aliases.where(EntityRow.type == type)
    return (list((await s.execute(names)).all()), list((await s.execute(aliases)).all()))


async def find_entity_by_name(name: str, type: str | None = None) -> NameMatch:
    """Сущность по имени с постоянным порядком выбора.

    Уровни: точное имя → точный псевдоним → целое слово имени → часть слова.
    Регистр и пробелы по краям не важны. Берётся лучший уровень; если на нём
    несколько разных сущностей — не выбираем молча, а отдаём кандидатов
    (по возрастанию id). До 26.12.2026 здесь был `ILIKE '%имя%' LIMIT 1` без
    сортировки: из двух тёзок возвращался случайный."""
    needle = _norm(name)
    if not needle:
        return NameMatch()
    async with get_session() as s:
        name_rows, alias_rows = await _rows(s, needle, type)
    best: dict[int, tuple[int, str]] = {}

    def offer(entity_id: int, entity_name: str, level: int | None) -> None:
        if level is not None and (entity_id not in best or level < best[entity_id][0]):
            best[entity_id] = (level, entity_name)

    for entity_id, entity_name in name_rows:
        offer(entity_id, entity_name, _name_level(needle, entity_name))
    for entity_id, entity_name, display_name in alias_rows:
        offer(entity_id, entity_name, EXACT_ALIAS if _norm(display_name) == needle else None)
    if not best:
        return NameMatch()
    top = min(level for level, _ in best.values())
    tied = sorted(eid for eid, (level, _) in best.items() if level == top)
    if len(tied) == 1:
        return NameMatch(entity_id=tied[0])
    return NameMatch(
        candidates=tuple({"id": eid, "name": best[eid][1]} for eid in tied[:CANDIDATES_LIMIT]),
        truncated=len(tied) > CANDIDATES_LIMIT,
    )


async def find_entity_by_alias(source: str, identifier: str) -> int | None:
    async with get_session() as s:
        return (await s.execute(
            select(EntityAliasRow.entity_id).where(
                EntityAliasRow.source == source,
                EntityAliasRow.identifier == identifier,
            )
        )).scalar_one_or_none()


async def resolve_entity_exact(name: str) -> int | None:
    """Exact (case-insensitive) resolve by entity name, then alias
    display_name — but ONLY when the match is unambiguous.

    With 21 разных «Дима» in the graph, the old `.limit(1)` (no ORDER BY)
    attached rel-extract edges to an arbitrary namesake — non-deterministic
    and, worse, it silently fused different people into one node. Ambiguous
    names now resolve to None: rel_extract skips the edge rather than
    polluting the graph. Distinct from find_entity_by_name, which also
    matches words and parts of the name — this path needs precision, not recall."""
    n = name.strip()
    async with get_session() as s:
        ids = list((await s.execute(
            select(EntityRow.id)
            .where(func.lower(EntityRow.name) == func.lower(n))
            .limit(2)
        )).scalars().all())
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            return None   # namesakes — ambiguous, refuse to guess
        alias_ids = list((await s.execute(
            select(EntityAliasRow.entity_id).distinct()
            .where(func.lower(EntityAliasRow.display_name) == func.lower(n))
            .limit(2)
        )).scalars().all())
        return alias_ids[0] if len(alias_ids) == 1 else None


async def get_entity(entity_id: int) -> EntityRow | None:
    """Сущность по id. Существует, чтобы вызывающему не приходилось открывать
    свою сессию и трогать таблицу напрямую (gateway так и делал)."""
    async with get_session() as s:
        return (await s.execute(
            select(EntityRow).where(EntityRow.id == entity_id)
        )).scalar_one_or_none()


async def list_relationships(entity_id: int, limit: int = 40) -> list[dict[str, Any]]:
    """Связи сущности в обе стороны, с именем и типом второго конца.

    Жила в `gateway/query.py` сырым SQL с двумя JOIN'ами по `entities` —
    то есть route-модуль ходил в графовые таблицы мимо этого слоя.
    """
    async with get_session() as s:
        rows = (await s.execute(text("""
            SELECT r.id, r.predicate, r.fact, r.confidence,
                   CASE WHEN r.subject_entity_id = :eid THEN 'out' ELSE 'in' END AS direction,
                   CASE WHEN r.subject_entity_id = :eid THEN eo.id ELSE es.id END AS other_id,
                   CASE WHEN r.subject_entity_id = :eid THEN eo.name ELSE es.name END AS other_name,
                   CASE WHEN r.subject_entity_id = :eid THEN eo.type ELSE es.type END AS other_type
            FROM relationships r
            JOIN entities es ON es.id = r.subject_entity_id
            JOIN entities eo ON eo.id = r.object_entity_id
            WHERE (r.subject_entity_id = :eid OR r.object_entity_id = :eid)
              AND r.is_current
            ORDER BY r.confidence DESC
            LIMIT :limit
        """), {"eid": entity_id, "limit": limit})).mappings().all()
    return [dict(r) for r in rows]
