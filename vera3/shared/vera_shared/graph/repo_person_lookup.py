"""Люди по регулярке имени: имя, username и отображаемые имена алиасов.

Нужно поиску (`brain_search.person_scope`): вопрос называет человека, а в графе он
записан кириллицей, латиницей или ником. Регулярка — синтаксис Postgres.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: Хватает на дубли одного человека и тёзок; больше — признак слишком общего имени.
MAX_PEOPLE_ROWS = 200


@dataclass(frozen=True)
class PersonNamesRow:
    """Человек графа: все его имена и аккаунты Telegram."""

    entity_id: int
    names: tuple[str, ...]
    username: str | None = None
    telegram_ids: frozenset[str] = frozenset()


_PEOPLE_BY_NAME = text(f"""
    SELECT e.id, e.name, e.attributes->>'username' AS username,
           array_agg(a.display_name ORDER BY a.id) AS aliases,
           array_agg(a.identifier) FILTER (
               WHERE a.source = 'telegram' AND starts_with(a.identifier, 'user:')) AS telegram_ids
    FROM entities e LEFT JOIN entity_aliases a ON a.entity_id = e.id
    WHERE e.type = 'person'
      AND (e.name ~* :rx OR e.attributes->>'username' ~* :rx
           OR EXISTS (SELECT 1 FROM entity_aliases x
                      WHERE x.entity_id = e.id AND x.display_name ~* :rx))
    GROUP BY e.id
    ORDER BY e.last_seen_at DESC, e.id DESC
    LIMIT {MAX_PEOPLE_ROWS}
""")


async def find_people_by_name_pattern(s: AsyncSession, pattern: str) -> list[PersonNamesRow]:
    """Люди, у которых имя, ник или алиас совпали с регуляркой; недавние — первыми."""
    return [PersonNamesRow(
        entity_id=row.id,
        names=tuple(dict.fromkeys(n for n in (row.name, *row.aliases) if n)),
        username=row.username,
        telegram_ids=frozenset(row.telegram_ids or ()),
    ) for row in (await s.execute(_PEOPLE_BY_NAME, {"rx": pattern})).all()]
