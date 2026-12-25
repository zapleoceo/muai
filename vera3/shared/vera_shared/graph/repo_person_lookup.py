"""Люди по регулярке имени: имя, username и отображаемые имена алиасов.

Нужно поиску (`brain_search.person_scope`): вопрос называет человека, а в графе он
записан кириллицей, латиницей или ником. Регулярка — синтаксис Postgres.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: Больше — имя слишком общее, и отрезанный тёзка сделал бы оставшегося ложно единственным.
MAX_PEOPLE_ROWS = 200


@dataclass(frozen=True)
class PersonNamesRow:
    """Человек графа: все его имена и аккаунты Telegram."""

    entity_id: int
    names: tuple[str, ...]
    username: str | None = None
    telegram_ids: frozenset[str] = frozenset()


# `named` дешёвым проходом оставляет людей хотя бы с одним словом, затем считаются слова: у
# частого имени («Ольга Смячко») потолок строк занимают только люди с нужным числом слов.
_PEOPLE_BY_NAME = text(f"""
    WITH named AS MATERIALIZED (
        SELECT e.id FROM entities e
        WHERE e.type = 'person'
          AND (e.name ~* :any_word OR e.attributes->>'username' ~* :any_word
               OR EXISTS (SELECT 1 FROM entity_aliases x
                          WHERE x.entity_id = e.id AND x.display_name ~* :any_word)))
    SELECT e.id, e.name, e.attributes->>'username' AS username,
           array_agg(a.display_name ORDER BY a.id) AS aliases,
           array_agg(a.identifier) FILTER (
               WHERE a.source = 'telegram' AND starts_with(a.identifier, 'user:')) AS telegram_ids
    FROM named JOIN entities e ON e.id = named.id
    LEFT JOIN entity_aliases a ON a.entity_id = e.id
    WHERE (SELECT count(*) FROM unnest(CAST(:words AS text[])) AS word
           WHERE e.name ~* word OR e.attributes->>'username' ~* word
              OR EXISTS (SELECT 1 FROM entity_aliases x
                         WHERE x.entity_id = e.id AND x.display_name ~* word)) >= :needed
    GROUP BY e.id
    ORDER BY e.last_seen_at DESC, e.id DESC
    LIMIT {MAX_PEOPLE_ROWS}
""")


async def find_people_by_name_pattern(s: AsyncSession, patterns: list[str],
                                      needed: int = 1) -> list[PersonNamesRow]:
    """Люди, у которых в имени, нике или алиасах нашлось не меньше `needed` слов (регулярка на
    слово). Набрался полный потолок строк — список неполон, судить по нему нельзя: пусто."""
    rows = (await s.execute(_PEOPLE_BY_NAME, {
        "any_word": "|".join(patterns), "words": patterns, "needed": needed})).all()
    if len(rows) >= MAX_PEOPLE_ROWS:
        return []
    return [PersonNamesRow(
        entity_id=row.id,
        names=tuple(dict.fromkeys(n for n in (row.name, *row.aliases) if n)),
        username=row.username,
        telegram_ids=frozenset(row.telegram_ids or ()),
    ) for row in rows]
