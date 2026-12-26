"""Чтение для карты людей (`people_map`): имена, рабочие проекты и небольшие группы. Только SELECT.

Проект и группа берутся, только если в них есть сам центр карты: чужой чат трёх собеседников
не говорит, что их что-то связывает с центром."""
from __future__ import annotations

from typing import NamedTuple

from sqlalchemy import bindparam, text

from vera_shared.db.engine import get_session

#: Меньше трёх — не круг, больше шестидесяти — площадка, где люди друг друга не знают.
GROUP_MIN, GROUP_MAX = 3, 60


class MapPerson(NamedTuple):
    name: str
    username: str | None


async def map_people(ids: list[int]) -> dict[int, MapPerson]:
    """Имя и ник только у людей: группы, боты и организации на карту не попадают."""
    if not ids:
        return {}
    async with get_session() as s:
        rows = (await s.execute(
            text("SELECT id, name, attributes->>'username' FROM entities "
                 "WHERE type = 'person' AND id IN :ids")
            .bindparams(bindparam("ids", expanding=True)), {"ids": ids})).all()
    return {r[0]: MapPerson(r[1], r[2]) for r in rows}


async def project_people(ids: list[int], center_id: int, owner_id: int | None) -> dict[str, set[int]]:
    """Рабочий проект центра → люди из `ids`, писавшие в его чатах (`project_membership`).

    Владельца среди людей проекта нет намеренно: чаты проектов взяты из его собственных диалогов,
    поэтому он участвует в каждом проекте, у которого есть чат."""
    if not ids:
        return {}
    async with get_session() as s:
        rows = (await s.execute(
            text("SELECT pm.project, a.entity_id FROM entity_aliases a "
                 "JOIN project_membership pm ON pm.kind = 'person' "
                 "AND a.identifier = 'user:' || pm.key "
                 "WHERE a.source = 'telegram' AND a.entity_id IN :ids "
                 "AND pm.source = 'derived:chat' AND pm.project IN ('itstep', 'veranda') "
                 "AND EXISTS (SELECT 1 FROM project_membership chat WHERE chat.project = pm.project "
                 "AND chat.kind = 'chat' AND (chat.source LIKE 'folder:%' OR chat.source LIKE 'name:%')) "
                 "AND (:is_owner OR EXISTS (SELECT 1 FROM project_membership own "
                 "WHERE own.project = pm.project AND own.kind = 'person' AND own.source = 'derived:chat' "
                 "AND 'user:' || own.key IN (SELECT identifier FROM entity_aliases "
                 "WHERE source = 'telegram' AND entity_id = :center)))")
            .bindparams(bindparam("ids", expanding=True)),
            {"ids": ids, "center": center_id, "is_owner": center_id == owner_id})).all()
    out: dict[str, set[int]] = {}
    for project, entity_id in rows:
        out.setdefault(project, set()).add(entity_id)
    return out


async def group_people(ids: list[int], center_id: int) -> dict[tuple[int, str], set[int]]:
    """Небольшая группа центра (номер, название) → её текущие участники из `ids`."""
    if not ids:
        return {}
    async with get_session() as s:
        rows = (await s.execute(
            text("SELECT g.id, g.name, m.child_entity_id FROM memberships m "
                 "JOIN entities g ON g.id = m.parent_entity_id "
                 "WHERE g.type IN ('group', 'supergroup') AND m.is_current AND m.source = 'telegram' "
                 "AND m.child_entity_id IN :ids AND m.parent_entity_id IN ("
                 "  SELECT parent_entity_id FROM memberships WHERE is_current AND source = 'telegram' "
                 "  AND parent_entity_id IN (SELECT parent_entity_id FROM memberships "
                 "  WHERE is_current AND source = 'telegram' AND child_entity_id = :center) "
                 "  GROUP BY parent_entity_id HAVING COUNT(DISTINCT child_entity_id) BETWEEN :low AND :high)")
            .bindparams(bindparam("ids", expanding=True)),
            {"ids": ids, "center": center_id, "low": GROUP_MIN, "high": GROUP_MAX})).all()
    out: dict[tuple[int, str], set[int]] = {}
    for group_id, name, entity_id in rows:
        out.setdefault((group_id, name), set()).add(entity_id)
    return out
