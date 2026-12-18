"""Люди по регулярке имени: имя, username и отображаемые имена алиасов одной строкой.

Нужно поиску (`brain_search.person_scope`): вопрос называет человека, а в графе он
записан кириллицей, латиницей или ником. Регулярка — синтаксис Postgres (`\\m`).
"""
from __future__ import annotations

from sqlalchemy import text

from vera_shared.db.engine import get_session

#: Хватает на дубли одного человека и тёзок; больше — признак слишком общей основы.
MAX_PEOPLE_ROWS = 200

_PEOPLE_BY_NAME = text(f"""
    SELECT e.id, e.name || ' ' || coalesce(e.attributes->>'username', '') || ' ' ||
           coalesce(string_agg(a.display_name, ' '), '') AS names
    FROM entities e LEFT JOIN entity_aliases a ON a.entity_id = e.id
    WHERE e.type = 'person'
      AND (e.name ~* :rx OR e.attributes->>'username' ~* :rx
           OR EXISTS (SELECT 1 FROM entity_aliases x
                      WHERE x.entity_id = e.id AND x.display_name ~* :rx))
    GROUP BY e.id, e.name, e.attributes
    LIMIT {MAX_PEOPLE_ROWS}
""")


async def find_people_by_name_pattern(pattern: str) -> list[tuple[int, str]]:
    """(id, все имена строкой) людей, у которых имя, ник или алиас совпали с регуляркой."""
    async with get_session() as s:
        return [(row[0], row[1] or "") for row in
                (await s.execute(_PEOPLE_BY_NAME, {"rx": pattern})).all()]
