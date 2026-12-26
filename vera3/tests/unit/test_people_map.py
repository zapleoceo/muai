"""Карта людей: близость по общению, кольца, круги без повторов и ответ `people/map`. Данные выдуманные."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.auth import OWNER_ID
from dashboard.console.vera.gate import PREFIX
from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_graph_entities import MembershipRow
from vera_shared.db.models_graph_relations import PairStatsRow
from vera_shared.graph import repo
from vera_shared.graph.manual_roles import set_manual_role
from vera_shared.graph.pair_stats import PairStats, ordered
from vera_shared.graph.people_map import (
    FAMILY,
    FRIENDS,
    OTHER,
    OUTER_RING,
    assign_circles,
    closeness,
    people_map,
    ring_of,
)
from vera_shared.timeutil import utc_naive_now

NOW = datetime(2026, 12, 1)


def test_closeness_prefers_direct_and_recent_contact():
    direct = PairStats(dm_days=20, active_days=20, last_at=NOW)
    shared = PairStats(co_days=20, active_days=20, last_at=NOW)
    old = PairStats(dm_days=20, active_days=20, last_at=NOW - timedelta(days=365))
    assert closeness(direct, NOW) == 20
    assert closeness(shared, NOW) == closeness(old, NOW) == 10
    assert closeness(PairStats(), NOW) == 0


def test_ring_needs_both_place_and_enough_contact():
    assert [ring_of(place, 100) for place in (0, 4, 5, 15, 50, 149, 150)] == [0, 0, 1, 2, 3, 3, OUTER_RING]
    assert ring_of(0, 1.0) == 3 and ring_of(0, 0.0) == OUTER_RING


def test_circles_put_everyone_once_and_prefer_groups_of_close_people():
    rings = {1: 0, 2: 1, 3: 1, 4: 2, 5: 4, 6: 4, 7: 4, 8: 4, 9: 4}
    roles = {1: {"spouse_of", "friend_of"}, 8: {"friend_of"}}
    groups = {(90, "Дальние"): {5, 6, 7}, (91, "Двор"): {1, 2, 3, 4}}
    names, assign = assign_circles(rings, roles, {"veranda": {2}}, groups)
    assert names == [FAMILY, FRIENDS, "Проект: Veranda", OTHER]  # от «Двора» осталось двое, «Дальние» все в последнем кольце
    assert set(assign) == set(rings)
    assert names[assign[1]] == FAMILY and names[assign[2]] == "Проект: Veranda"
    assert names[assign[8]] == FRIENDS and names[assign[9]] == OTHER
    names, _ = assign_circles(rings, roles, {}, groups)
    assert names == [FAMILY, FRIENDS, "Чат: Двор", OTHER]


def test_no_people_means_no_circles():
    assert assign_circles({}, {}, {}, {}) == ([], {})


async def _person(name: str, tg: str) -> int:
    return await repo.upsert_entity(type="person", name=name, source="telegram", identifier=f"user:{tg}")


async def _contact(a: int, b: int, days: int, ago: int = 0) -> None:
    low, high = ordered(a, b)
    when = utc_naive_now() - timedelta(days=ago)
    async with get_session() as s:
        s.add(PairStatsRow(entity_a=low, entity_b=high, dm_days=days, dm_msgs=days, active_days=days,
                           first_at=when - timedelta(days=days), last_at=when, computed_at=when))
        await s.commit()


@pytest.mark.asyncio
async def test_map_endpoint_centers_on_owner_and_on_anyone(sqlite_db):
    owner, near, far, role = (await _person("Лев Примеров", str(OWNER_ID)), await _person("Арва Ветров", "11"),
                              await _person("Орсо Лунёв", "12"), await _person("Нелла Норкин", "13"))
    group = await repo.upsert_entity(type="group", name="Двор", source="telegram", identifier="chat:5")
    await _contact(owner, near, 40)
    await _contact(owner, far, 1, ago=300)
    await _contact(near, far, 12)
    await set_manual_role(owner, role, "coworkers", "console")
    await repo.upsert_relationship(subject_entity_id=owner, object_entity_id=group, predicate="works_at", confidence=0.9)
    async with get_session() as s:
        s.add(ProjectMembershipRow(project="veranda", kind="chat", key="500", source="name:veranda"))
        s.add(ProjectMembershipRow(project="veranda", kind="person", key="11", source="derived:chat"))
        await s.commit()
    async with client(console_app()) as c:
        data = (await c.get(f"{PREFIX}/people/map")).json()
        assert data["center"]["id"] == data["owner_id"] == owner
        assert [p["id"] for p in data["people"]] == [near, far, role]
        first = data["people"][0]
        assert first["ring"] == 0 and first["days"] == 40 and first["last_at"] and not first["has_avatar"]
        assert data["circles"][first["circle"]] == {"name": "Проект: Veranda", "count": 1, "other": False}
        assert data["people"][2]["role"] == "работает с" and data["people"][2]["last_at"] is None
        around = (await c.get(f"{PREFIX}/people/map", params={"center": far})).json()
        assert around["center"]["id"] == far and {p["id"] for p in around["people"]} == {owner, near}
        assert (await c.get(f"{PREFIX}/people/map", params={"center": 999})).status_code == 404


async def _circles(center: int, owner: int) -> dict[str, set[str]]:
    data = await people_map(center, owner)
    return {c["name"]: {p["name"] for p in data["people"] if p["circle"] == n} for n, c in enumerate(data["circles"])}


@pytest.mark.asyncio
async def test_circle_is_a_chat_or_project_only_when_the_centre_is_in_it(sqlite_db):
    """Трое пишут центру порознь и сидят в чате и проекте, где центра нет: общим это называть нельзя."""
    owner, center = await _person("Лев Примеров", str(OWNER_ID)), await _person("Арва Ветров", "11")
    names = {"Орсо Лунёв", "Нелла Норкин", "Мирон Уткин"}
    friends = [await _person(name, str(20 + n)) for n, name in enumerate(sorted(names))]
    group = await repo.upsert_entity(type="group", name="Двор", source="telegram", identifier="chat:5")

    async def join(*rows) -> None:
        async with get_session() as s:
            s.add_all(rows)
            await s.commit()

    for friend in friends:
        await _contact(center, friend, 30)
        await _contact(owner, friend, 30)
    await join(*(MembershipRow(parent_entity_id=group, child_entity_id=f, source="telegram") for f in friends))
    assert await _circles(center, owner) == await _circles(owner, owner) == {OTHER: names}
    await join(MembershipRow(parent_entity_id=group, child_entity_id=center, source="telegram", is_current=False))
    assert await _circles(center, owner) == {OTHER: names}  # вышел из чата
    await join(MembershipRow(parent_entity_id=group, child_entity_id=owner, source="telegram"))
    assert await _circles(owner, owner) == {"Чат: Двор": names} and await _circles(center, owner) == {OTHER: names}

    await join(*(ProjectMembershipRow(project="veranda", kind="person", key=str(20 + n), source="derived:chat") for n in range(3)),
               ProjectMembershipRow(project="veranda", kind="chat", key="500", source="name:veranda"))
    assert await _circles(owner, owner) == {"Проект: Veranda": names}  # чаты проектов — из диалогов владельца
    assert await _circles(center, owner) == {OTHER: names}
    await join(ProjectMembershipRow(project="veranda", kind="person", key="11", source="derived:chat"))
    assert await _circles(center, owner) == {"Проект: Veranda": names}


@pytest.mark.asyncio
async def test_relatives_stay_near_and_are_marked_as_not_ranked_by_contact(sqlite_db):
    owner, kin = await _person("Лев Примеров", str(OWNER_ID)), await _person("Арва Ветров", "11")
    await set_manual_role(owner, kin, "spouses", "console")
    row = (await people_map(owner, owner))["people"][0]
    assert (row["ring"], row["lifted"]) == (2, True)
    await _contact(owner, kin, 40)
    row = (await people_map(owner, owner))["people"][0]
    assert (row["ring"], row["lifted"]) == (0, False)


@pytest.mark.asyncio
async def test_map_without_owner_or_contacts_is_empty(sqlite_db):
    async with client(console_app()) as c:
        assert (await c.get(f"{PREFIX}/people/map")).json() == {
            "center": None, "owner_id": None, "people": [], "circles": []}
    assert await people_map(await _person("Арва Ветров", "11")) == {"people": [], "circles": []}
