"""Слияние без владельца: только с доказательством, с пределом, с отменой; догадки уходят в Офис."""
from __future__ import annotations

from datetime import datetime

import pytest
from dashboard import duplicates_repo
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph import (
    EntityAliasRow,
    EntityRow,
    RelationshipRow,
)
from vera_shared.db.models_links import (
    EntityNicknameRow,
    EventEntityRow,
    VoiceSpeakerMapRow,
)
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.graph import auto_merge, collisions, guess_handover
from vera_shared.graph.suggestions import propose_merge, reject_pair
from vera_shared.journal.undo import undo_entry
from vera_shared.projects.rules import OWNER_TG_ID

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]


async def add(name: str, *aliases: tuple[str, str], type_: str = "person", **attrs) -> int:
    async with get_session() as s:
        row = EntityRow(type=type_, name=name, attributes=attrs)
        s.add(row)
        await s.flush()
        s.add_all([EntityAliasRow(entity_id=row.id, source=src, identifier=ident, confidence=1.0)
                   for src, ident in aliases])
        return row.id


async def twins(n: int, first: str = "Ivan Testov", second: str = "Иван Тестов") -> tuple[int, int]:
    mail = f"t{n}@corp.example"
    return (await add(first, ("gmail", mail)),
            await add(second, ("slack", f"user:U{n}"), email=mail))


async def alive() -> set[int]:
    async with get_session() as s:
        return set((await s.execute(select(EntityRow.id))).scalars())


async def undo(audit_id: int) -> None:
    async with get_session() as s:
        await undo_entry(s, audit_id, "test", False)


async def snapshot() -> dict[str, list]:
    async with get_session() as s:
        links = (await s.execute(select(EventEntityRow))).scalars().all()
        rels = (await s.execute(select(RelationshipRow))).scalars().all()
        nicks = (await s.execute(select(EntityNicknameRow))).scalars().all()
        voices = (await s.execute(select(VoiceSpeakerMapRow))).scalars().all()
        return {"links": sorted((r.event_id, r.entity_id, r.role, r.token, r.source_of_link) for r in links),
                "rels": sorted((r.id, r.subject_entity_id, r.object_entity_id) for r in rels),
                "nicks": sorted((r.id, r.entity_id, r.token) for r in nicks),
                "voices": sorted((r.key, r.entity_id) for r in voices)}


async def test_merge_and_undo_keep_event_links_nicknames_and_voices():
    keep, drop = await twins(1)
    other = await add("Third Person")
    async with get_session() as s:
        events = [EventRow(source="telegram", source_event_id=str(n), content_text="x",
                           occurred_at=datetime(2026, 9, 1), triage_status="done") for n in range(3)]
        s.add_all(events)
        await s.flush()
        ids = [e.id for e in events]
        s.add_all([
            EventEntityRow(event_id=ids[0], entity_id=drop, role="author", token="", source_of_link="alias"),
            # одно событие у обоих: строка дубля удаляется при слиянии
            EventEntityRow(event_id=ids[1], entity_id=drop, role="author", token="", source_of_link="alias"),
            EventEntityRow(event_id=ids[1], entity_id=keep, role="author", token="", source_of_link="alias"),
            EventEntityRow(event_id=ids[2], entity_id=drop, role="speaker", token="S1", source_of_link="manual"),
            EventEntityRow(event_id=ids[2], entity_id=keep, role="author", token="", source_of_link="alias"),
            RelationshipRow(subject_entity_id=keep, predicate="coworker_of", object_entity_id=other),
            RelationshipRow(subject_entity_id=keep, predicate="friend_of", object_entity_id=other),
            RelationshipRow(subject_entity_id=drop, predicate="spouse_of", object_entity_id=other),
            EntityNicknameRow(entity_id=drop, token="ВП"),
            VoiceSpeakerMapRow(kind="voiceprint", key="vp-1", entity_id=drop)])
    before = await snapshot()

    [decision] = await collisions.merge_email_collision_pairs(dry_run=False)

    assert (decision["keeper"], decision["merged"]) == (keep, drop)
    after = await snapshot()
    assert {row[1] for row in after["links"]} == {keep} and len(after["links"]) == 4
    assert [row[1:] for row in after["nicks"]] == [(keep, "ВП")]
    assert after["voices"] == [("vp-1", keep)]
    assert {row[1:] for row in after["rels"]} == {(keep, other)} and len(after["rels"]) == 3

    await undo(decision["audit_id"])
    assert await snapshot() == before


async def test_report_is_the_default_and_changes_nothing():
    await twins(1)
    await propose_merge(await add("A"), await add("B"), confidence=0.7, reason="x")
    before = await alive()
    report = await auto_merge.run()
    assert (report["would_merge"], report["by_kind"], report["guesses"]) == (1, {"email": 1}, 1)
    assert len(await collisions.merge_email_collision_pairs()) == 1
    assert await alive() == before
    async with get_session() as s:
        assert not (await s.execute(select(McpAuditRow))).scalars().all()
        assert not (await s.execute(select(RoomTaskRow))).scalars().all()


async def test_a_pass_stops_at_the_limit():
    for n in range(3):
        await twins(n)
    report = await auto_merge.run(apply=True, limit=2)
    assert (report["would_merge"], len(report["audit_ids"])) == (3, 2)
    assert (await auto_merge.run())["would_merge"] == 1


async def test_email_needs_the_same_name_and_a_work_address():
    await twins(1, second="Petro Inshyi")
    await add("Ivan Testov", ("gmail", "one@gmail.com"))
    await add("Ivan Testov", email="one@gmail.com")
    assert (await auto_merge.run())["would_merge"] == 0


async def test_username_pair_merges_into_the_chat_but_not_two_accounts():
    chat = await add("News", ("telegram", "chat:-100"), type_="channel", username="news")
    person = await add("news", ("telegram", "user:5"), username="News")
    await add("A", ("telegram", "user:6"), username="moved")
    await add("B", ("telegram", "user:7"), username="moved")
    report = await auto_merge.run(apply=True)
    assert report["by_kind"] == {"username": 1}
    assert chat in await alive() and person not in await alive()


async def test_migrated_chat_needs_proof_and_same_name_people_are_only_a_guess():
    await add("Team", ("telegram", "chat:1"), type_="group", tg_id=1)
    await add("Team", ("telegram", "chat:2"), type_="supergroup", tg_id=2, migrated_from=1)
    await add("Other", ("telegram", "chat:3"), type_="group", tg_id=3)
    await add("Other", ("telegram", "chat:4"), type_="supergroup", tg_id=4)
    await add("Ivan Testov", ("telegram", "user:9"))
    await add("Иван Тестов", ("slack", "user:U9"))
    assert (await auto_merge.run())["by_kind"] == {"telegram": 1}


async def test_owner_and_settled_pairs_are_left_alone():
    await add("Dmitry Testov", ("telegram", f"user:{OWNER_TG_ID}"), ("gmail", "d@corp.example"))
    await add("Dmitry Testov", email="d@corp.example")
    await reject_pair(*await twins(2), "разные")
    before = await alive()
    report = await auto_merge.run(apply=True)
    assert (report["would_merge"], report["protected"]) == (0, 1)
    assert await alive() == before


async def test_an_undone_merge_is_not_repeated():
    await twins(1)
    [audit_id] = (await auto_merge.run(apply=True))["audit_ids"]
    await undo(audit_id)
    assert (await auto_merge.run())["would_merge"] == 0
    assert await collisions.merge_email_collision_pairs() == []


async def test_guesses_go_to_one_office_card_and_leave_the_owner_queue():
    a, b = await add("Ivan Testov"), await add("Иван Тестов")
    await propose_merge(a, b, confidence=0.7, reason="то же имя")
    assert [i.kind for i in await duplicates_repo.load_queue()] == ["suggestion"]

    task_id = (await auto_merge.run(apply=True))["guess_task"]

    assert await duplicates_repo.load_queue() == []
    assert await guess_handover.hand_over() is None
    async with get_session() as s:
        [card] = (await s.execute(select(RoomTaskRow))).scalars().all()
    assert card.task_id == task_id and card.personal
    assert f"{a}, {b}" in card.next_action and "Testov" not in card.next_action
