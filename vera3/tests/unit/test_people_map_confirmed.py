"""Круги опираются на доказанное членство/роль, но не на догадки о людях."""
from __future__ import annotations

from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.auth import OWNER_ID
from dashboard.console.vera.gate import PREFIX
from sqlalchemy import select
from test_people_map import _contact, _person
from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_graph_entities import MembershipRow
from vera_shared.db.models_graph_relations import (
    ConnectionSuppressionRow,
    RelationshipRow,
)
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_pair_roles import PairRoleInferenceRow
from vera_shared.graph import repo
from vera_shared.graph.manual_roles import MANUAL_FACT, set_manual_role
from vera_shared.graph.pair_stats import ordered
from vera_shared.graph.people_map import (
    COLLEAGUES,
    FAMILY,
    FRIENDS,
    OTHER,
    OUTER_RING,
    assign_circles,
)
from vera_shared.graph.rel_canon import canonical_edge
from vera_shared.journal.undo import undo_entry
from vera_shared.timeutil import utc_naive_now


async def _infer(a: int, b: int, predicate: str, direction: str) -> None:
    low, high = ordered(a, b)
    async with get_session() as s:
        s.add(PairRoleInferenceRow(
            entity_a=low, entity_b=high, predicate=predicate, direction=direction, confidence=0.99,
            rationale="непроверенная догадка", quotes=["Привет", "Спасибо"],
            evidence_hash="synthetic",
        ))


def _by_id(data: dict) -> dict[int, tuple[str, dict]]:
    return {person["id"]: (data["circles"][person["circle"]]["name"], person) for person in data["people"]}


@pytest.mark.asyncio
async def test_map_roles_and_circle_labels_require_evidence_not_inference(sqlite_db):
    owner = await _person("Центр", str(OWNER_ID))
    people = [await _person(f"Собеседник {n}", str(100 + n)) for n in range(14)]
    kin, friend, coworker, fake_kin, fake_parent, fake_friend, fake_work, orphan, project, *chat = people
    await set_manual_role(owner, kin, "spouses", "console")
    await set_manual_role(owner, friend, "friends", "dashboard")
    await set_manual_role(owner, coworker, "coworkers", "console")
    await _infer(owner, fake_kin, "spouse_of", "both")
    await _infer(owner, fake_parent, "parent_of", "a_to_b")
    await _infer(owner, fake_friend, "friend_of", "both")
    await _infer(owner, fake_work, "coworker_of", "both")
    # NULL source + confidence 1 + wording are not evidence of an owner edit.
    await repo.upsert_relationship(subject_entity_id=owner, object_entity_id=orphan,
                                   predicate="spouse_of", fact=MANUAL_FACT, confidence=1)
    await _infer(owner, friend, "spouse_of", "both")  # даже если модель поглотила дружбу в Connection
    await _infer(owner, project, "parent_of", "a_to_b")
    await _contact(owner, project, 20)
    for person in chat:
        await _contact(owner, person, 30)
    group = await repo.upsert_entity(type="group", name=FAMILY, source="telegram", identifier="chat:12")
    async with get_session() as s:
        s.add_all([
            ProjectMembershipRow(project="veranda", kind="chat", key="500", source="name:veranda"),
            ProjectMembershipRow(project="veranda", kind="person", key="108", source="derived:chat"),
            # Untrusted old guess does not put this person into the project.
            ProjectMembershipRow(project="veranda", kind="person", key="103", source="llm:guess"),
            *(MembershipRow(parent_entity_id=group, child_entity_id=person, source="telegram")
              for person in (owner, friend, *chat)),
        ])
    async with client(console_app()) as c:
        response = await c.get(f"{PREFIX}/people/map")
        assert response.status_code == 200
        data = response.json()
    by_id = _by_id(data)
    assert set(by_id) == set(people) and sum(row["count"] for row in data["circles"]) == len(people)
    assert by_id[kin][0] == FAMILY and by_id[kin][1]["lifted"]
    assert by_id[friend][0] == FRIENDS and by_id[friend][1]["role"]
    assert by_id[coworker][0] == COLLEAGUES
    assert by_id[project][0] == "Проект: Veranda" and by_id[project][1]["role"] is None
    assert all(by_id[p][0] == "Чат: Семья" for p in chat)
    for person in (fake_kin, fake_parent, fake_friend, fake_work, orphan):
        circle, row = by_id[person]
        assert circle == OTHER and row["role"] is None
        assert not row["lifted"] and row["ring"] == OUTER_RING


@pytest.mark.asyncio
async def test_newer_owner_rejection_and_undo_and_agent_role_not_promoted(sqlite_db):
    owner = await _person("Центр", str(OWNER_ID))
    rejected, real, agent_role, changed = [await _person(f"Собеседник {i}", str(i + 300)) for i in range(4)]
    await set_manual_role(owner, rejected, "spouses", "console")
    await set_manual_role(owner, real, "friends", "console")
    disabled = await set_manual_role(owner, real, "spouses", "console")
    await set_manual_role(owner, agent_role, "spouses", "dot")
    await set_manual_role(owner, changed, "spouses", "console")
    async with get_session() as s:
        await undo_entry(s, disabled, "console", force=False)
        low, high = ordered(owner, rejected)
        s.add(ConnectionSuppressionRow(entity_a=low, entity_b=high, predicate="spouse_of",
                                       created_at=utc_naive_now() + timedelta(days=1)))
        a, p, b = canonical_edge(owner, "spouse_of", changed)
        row = (await s.execute(select(RelationshipRow).where(
            RelationshipRow.subject_entity_id == a, RelationshipRow.object_entity_id == b,
            RelationshipRow.predicate == p))).scalar_one()
        entries = (await s.execute(select(McpAuditRow).where(
            McpAuditRow.target_id == row.id, McpAuditRow.target_kind == "relationship"))).scalars().all()
        # A later non-owner change cannot reuse the old owner's receipt.
        original = next(entry for entry in entries if entry.client == "console")
        s.add(McpAuditRow(client="agent", tool="relationship_set", args={}, target_kind="relationship",
                         target_id=row.id, before=original.after, after=original.after))
    for person in (rejected, real, agent_role, changed):
        await _contact(owner, person, 20)
    async with client(console_app()) as c:
        data = (await c.get(f"{PREFIX}/people/map")).json()
    by_id = _by_id(data)
    assert by_id[real][0] == FRIENDS
    assert all(by_id[p][0] == OTHER and not by_id[p][1]["lifted"] for p in (rejected, agent_role, changed))


def test_reclassifies_populated_all_eight_circles_no_loss_or_implicit_fallback():
    # Synthetic 1168 contacts: every contact is assigned exactly once, and unclassified
    # contacts stay unclassified. A chat named like a reserved role is clearly a chat.
    rings = {i: 0 if i < 30 else OUTER_RING for i in range(1, 1169)}
    roles = {1: {"parent_of"}, 2: {"friend_of"}, 3: {"coworker_of"}}
    projects = {"itstep": set(range(4, 8)), "veranda": set(range(8, 11)), "family": set(range(27, 30))}
    groups = {(1, "Семья"): set(range(11, 15)), (2, "Двор"): set(range(15, 19))}
    names, assign = assign_circles(rings, roles, projects, groups)
    assert set(names) == {FAMILY, FRIENDS, COLLEAGUES, "Проект: IT STEP", "Проект: Veranda",
                          "Чат: Семья", "Чат: Двор", OTHER}
    assert set(assign) == set(rings) and len(assign) == 1168
    assert names[assign[27]] == names[assign[1000]] == OTHER
    assert assign_circles(rings, roles, projects, groups) == (names, assign)
