"""Справочник имён для осмысления разговоров: кого и что могла услышать машина.

Распознавание на ноутбуке идёт на NPU, а тот не принимает подсказку с именами
(см. docs/listener.md), поэтому ослышки правит выжимка — тем же вызовом, что и
раньше. Здесь только выборка имён.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import bindparam, text

from vera_shared.control import get_control
from vera_shared.db.engine import get_session
from vera_shared.graph.pair_stats import WORK_PROJECTS

#: Ручной список через запятую в `app_control`: продукты и термины, которых нет
#: среди людей (названия проектов, систем).
TERMS_KEY = "voice_name_terms"
PEOPLE_DAYS = 30
MAX_PEOPLE = 80
MAX_NAME_CHARS = 60

_PEOPLE_SQL = text("""
    SELECT e.name
    FROM events ev
    JOIN event_entities ee ON ee.event_id = ev.id
    JOIN entities e ON e.id = ee.entity_id
    WHERE ev.occurred_at > :since
      AND ev.project IN :projects
      AND e.type = 'person'
      AND ee.role IN ('author', 'recipient', 'participant')
    GROUP BY e.id, e.name
    ORDER BY count(*) DESC
    LIMIT :limit
""").bindparams(bindparam("projects", expanding=True))


def merge_names(terms: list[str], people: list[str]) -> list[str]:
    """Термины первыми, дубли без учёта регистра и мусорно длинные — вон."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in [*terms, *people]:
        name = " ".join(raw.split())
        if not name or len(name) > MAX_NAME_CHARS or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        out.append(name)
    return out


async def load_voice_names() -> list[str]:
    terms = (await get_control(TERMS_KEY)).split(",")
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=PEOPLE_DAYS)
    async with get_session() as s:
        people = (await s.execute(_PEOPLE_SQL, {
            "since": since, "projects": list(WORK_PROJECTS), "limit": MAX_PEOPLE,
        })).scalars().all()
    return merge_names(terms, list(people))
