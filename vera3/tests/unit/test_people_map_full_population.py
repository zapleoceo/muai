"""Полный путь GET people/map: выдуманные 1168 собеседников, шесть ложных семейных ролей."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.auth import OWNER_ID
from dashboard.console.vera.gate import PREFIX
from sqlalchemy import func, select
from test_people_map import _person
from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_graph_entities import (
    EntityAliasRow,
    EntityRow,
    MembershipRow,
)
from vera_shared.db.models_graph_relations import PairStatsRow, RelationshipRow
from vera_shared.db.models_pair_roles import PairRoleInferenceRow
from vera_shared.graph.manual_roles import set_manual_role
from vera_shared.graph.people_map import COLLEAGUES, FAMILY, FRIENDS, OTHER
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_entire_people_map_reclassifies_without_touching_original_rows(sqlite_db):
    owner = await _person("Синтетический центр", str(OWNER_ID))
    now = utc_naive_now()
    async with get_session() as s:
        rows = [EntityRow(type="person", name=f"Контакт {i}") for i in range(1168)]
        groups = [EntityRow(type="group", name="Семья"), EntityRow(type="group", name="Группа")]
        s.add_all([*rows, *groups])
        await s.flush()
        ids = [row.id for row in rows]
        s.add_all(PairStatsRow(entity_a=owner, entity_b=person, dm_days=20 if i < 22 else 1,
                               active_days=20 if i < 22 else 1, first_at=now, last_at=now)
                  for i, person in enumerate(ids))
        for project, people in (("itstep", ids[3:6]), ("veranda", ids[6:9])):
            source = "folder:ItStep" if project == "itstep" else "name:veranda"
            s.add(ProjectMembershipRow(project=project, kind="chat", key=project, source=source))
            for person in people:
                s.add(EntityAliasRow(entity_id=person, source="telegram", identifier=f"user:{person + 10000}"))
                s.add(ProjectMembershipRow(project=project, kind="person",
                                          key=str(person + 10000), source="derived:chat"))
        for group, people in zip(groups, (ids[9:12], ids[12:15]), strict=True):
            s.add_all(MembershipRow(parent_entity_id=group.id, child_entity_id=person, source="telegram")
                      for person in (owner, *people))
        # Шесть ложных родственников: один из проекта, один из чата, четыре без подтверждения.
        false_family = (ids[4], ids[10], *ids[30:34])
        s.add_all(PairRoleInferenceRow(entity_a=owner, entity_b=person, direction="both",
                                      predicate="spouse_of", confidence=0.99, evidence_hash="synthetic")
                  for person in false_family)
    for role, person in zip(("spouses", "friends", "coworkers"), ids[:3], strict=True):
        await set_manual_role(owner, person, role, "console")

    async with client(console_app()) as c:
        response = await c.get(f"{PREFIX}/people/map")
        assert response.status_code == 200
        data = response.json()
    by_id = {p["id"]: data["circles"][p["circle"]]["name"] for p in data["people"]}
    assert len(data["people"]) == len(by_id) == len(ids) == 1168 and set(by_id) == set(ids)
    assert {row["name"] for row in data["circles"]} == {
        FAMILY, FRIENDS, COLLEAGUES, OTHER, "Проект: IT STEP", "Проект: Veranda",
        "Чат: Семья", "Чат: Группа",
    }
    assert sum(row["count"] for row in data["circles"]) == len(ids)
    assert by_id[ids[0]] == FAMILY
    assert by_id[ids[4]] == "Проект: IT STEP" and by_id[ids[10]] == "Чат: Семья"
    assert all(by_id[person] == OTHER for person in ids[30:34])
    assert all(not p["lifted"] and p["role"] is None for p in data["people"] if p["id"] in false_family)

    async with get_session() as s:
        assert await s.scalar(select(func.count()).select_from(PairRoleInferenceRow)) == 6
        assert await s.scalar(select(func.count()).select_from(RelationshipRow)) == 3
        assert await s.scalar(select(func.count()).select_from(PairStatsRow)) == 1168
