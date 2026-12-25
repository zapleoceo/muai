"""Слияние без владельца: только с доказательством, с пределом, с отменой; догадки уходят в Офис."""
from __future__ import annotations

from datetime import datetime

import pytest
from dashboard import duplicates_repo
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph import (
    EntityAliasRow,
    EntityRow,
    RelationshipRow,
)
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_links import (
    EntityNicknameRow,
    EventEntityRow,
    VoiceSpeakerMapRow,
)
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_pair_roles import PairRoleInferenceRow, PairRoleRunRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.graph import auto_merge, collisions, guess_handover
from vera_shared.graph.merge_actions import apply_merge
from vera_shared.graph.merge_errors import MergeError
from vera_shared.graph.suggestions import propose_merge, reject_pair
from vera_shared.journal import audit
from vera_shared.journal.undo import UndoRefused, undo_entry
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.projects.rules import OWNER_TG_ID
from wiki_kit import add_facts, fact_id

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
    chat = await add("News", ("telegram", "chat:777"), type_="channel", username="news", tg_id=777)
    person = await add("news", ("telegram", "user:777"), username="News", tg_id=777)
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


async def test_the_same_username_in_another_network_is_another_person():
    await add("Anna", ("telegram", "user:5"), username="anna", tg_id=5)
    await add("Anna Other", ("instagram", "user:77"), username="anna")
    assert (await auto_merge.run())["would_merge"] == 0
    assert await duplicates_repo.load_queue() == []


async def test_a_person_whose_username_went_to_a_channel_is_not_merged_into_it():
    await add("News", ("telegram", "chat:100"), type_="channel", username="news", tg_id=100)
    await add("Ivan", ("telegram", "user:5"), username="news", tg_id=5)
    assert (await auto_merge.run())["would_merge"] == 0


async def attributes(entity_id: int) -> dict:
    async with get_session() as s:
        return dict((await s.get(EntityRow, entity_id)).attributes)


async def test_undo_waits_for_the_later_merge_and_then_restores_both():
    keep = await add("K", email="k@corp.example")
    first, second = await add("A", phone="1"), await add("B", title="dev")
    one = await apply_merge(keep, [first], "x", "test")
    two = await apply_merge(keep, [second], "x", "test")
    with pytest.raises(UndoRefused, match="сначала отмените более позднее слияние"):
        await undo(one["audit_id"])
    assert await alive() == {keep}
    await undo(two["audit_id"])
    await undo(one["audit_id"])
    assert await alive() == {keep, first, second}
    assert await attributes(keep) == {"email": "k@corp.example"}


async def test_undo_keeps_edits_made_after_the_merge():
    keep, drop, other = await add("K", city="old"), await add("D", phone="1", title="dev"), await add("X")
    async with get_session() as s:
        s.add_all([RelationshipRow(subject_entity_id=keep, predicate="friend_of", object_entity_id=other,
                                   confidence=0.5),
                   RelationshipRow(subject_entity_id=drop, predicate="friend_of", object_entity_id=other,
                                   confidence=0.9),
                   VoiceSpeakerMapRow(kind="voiceprint", key="vp-1", entity_id=drop)])
    done = await apply_merge(keep, [drop], "x", "test")
    async with get_session() as s:
        row = await s.get(EntityRow, keep)
        row.attributes = {**row.attributes, "phone": "2", "city": "new", "note": "added"}
        [edge] = (await s.execute(select(RelationshipRow))).scalars().all()
        edge.fact = "поправлено"
        (await s.execute(select(VoiceSpeakerMapRow))).scalar_one().entity_id = other
    await undo(done["audit_id"])
    assert await attributes(keep) == {"phone": "2", "city": "new", "note": "added"}
    assert await attributes(drop) == {"phone": "1", "title": "dev"}
    async with get_session() as s:
        edge = (await s.execute(select(RelationshipRow).where(
            RelationshipRow.subject_entity_id == keep))).scalar_one()
        assert (edge.fact, edge.confidence) == ("поправлено", 0.5)
        assert (await s.execute(select(VoiceSpeakerMapRow))).scalar_one().entity_id == other


@pytest.mark.parametrize(("table", "column"), [("knowledge_facts", "entity_id"), ("knowledge_facts", "author"),
                                               ("fin_parties", "entity_id"), ("inbox_items", None)])
async def test_a_card_referenced_outside_the_graph_is_not_merged_away(table, column):
    _, drop = await twins(1)
    async with get_session() as s:
        if table == "inbox_items":
            s.add(InboxItemRow(source_kind="event", source_ref="1", counterparty_entity_id=drop))
        else:
            await s.execute(text(f"CREATE TABLE {table} (entity_id, author)"))
            await s.execute(text(f"INSERT INTO {table} ({column}) VALUES (:v)"),
                            {"v": f"entity:{drop}" if table == "knowledge_facts" else drop})
    before = await alive()
    report = await auto_merge.run(apply=True)
    assert (report["would_merge"], report["referenced"]) == (0, 1)
    assert await alive() == before


async def test_undo_returns_pair_roles_but_quotes_never_reach_the_journal():
    keep, drop, other = await add("K"), await add("D"), await add("X")
    async with get_session() as s:
        s.add_all([
            PairRoleInferenceRow(entity_a=drop, entity_b=other, predicate="boss_of", direction="a_to_b",
                                 confidence=0.8, quotes=["личная цитата"], rationale="личная цитата",
                                 model="m", evidence_hash="h"),
            PairRoleRunRow(entity_a=drop, entity_b=other, evidence_hash="h", summary="личная цитата",
                           roles_found=1, cost_usd=0.1)])
    done = await apply_merge(keep, [drop], "x", "test")
    async with get_session() as s:
        assert not (await s.execute(select(PairRoleRunRow))).scalars().all()
        assert "цитата" not in str((await s.get(McpAuditRow, done["audit_id"])).before)
    await undo(done["audit_id"])
    async with get_session() as s:
        role = (await s.execute(select(PairRoleInferenceRow))).scalar_one()
        run = (await s.execute(select(PairRoleRunRow))).scalar_one()
    assert (role.entity_a, role.entity_b, role.predicate, role.confidence) == (drop, other, "boss_of", 0.8)
    assert (run.entity_a, run.roles_found, run.evidence_hash) == (drop, 1, "")


async def test_a_database_error_on_one_pair_does_not_stop_the_pass(monkeypatch):
    bad, good = await twins(1), await twins(2)

    async def flaky(keep, drops, reason, client):
        if keep == bad[0]:
            raise OperationalError("x", {}, Exception("lock timeout"))
        return await apply_merge(keep, drops, reason, client)

    monkeypatch.setattr(auto_merge, "apply_merge", flaky)
    report = await auto_merge.run(apply=True)
    assert report["failed"] == [{"keep": bad[0], "drop": bad[1], "error": "OperationalError"}]
    assert len(report["audit_ids"]) == 1 and good[1] not in await alive()


async def test_a_failed_handover_keeps_the_report(monkeypatch):
    async def broken():
        raise OperationalError("x", {}, Exception("gone"))

    await twins(1)
    monkeypatch.setattr(auto_merge, "hand_over", broken)
    report = await auto_merge.run(apply=True)
    assert (len(report["audit_ids"]), report["guess_error"]) == (1, "OperationalError")


async def test_a_guess_returned_by_undo_is_not_hidden_by_a_later_handed_one():
    a, b, c, d = [await add(n) for n in "ABCD"]
    await propose_merge(a, b, confidence=0.7, reason="первая")
    await reject_pair(a, c, "занять номер: SQLite отдал бы его заново")
    done = await apply_merge(a, [b], "x", "test")
    await propose_merge(c, d, confidence=0.7, reason="вторая")
    first = await guess_handover.hand_over()
    await undo(done["audit_id"])
    assert [i.reason for i in await duplicates_repo.load_queue()] == ["первая"]
    second = await guess_handover.hand_over()
    assert second not in (None, first)
    assert await duplicates_repo.load_queue() == []


async def test_journal_rows_without_the_id_list_mean_everything_up_to_the_last_number():
    await propose_merge(await add("A"), await add("B"), confidence=0.7, reason="x")
    [old] = await guess_handover.waiting_guesses()
    async with get_session() as s:
        await audit.record(s, client="vera_graph", tool=guess_handover.TOOL, args={"task_id": "merge-guesses-old"},
                           kind="handover", target_id=old["id"], before=None, after=None)
    await propose_merge(await add("C"), await add("D"), confidence=0.7, reason="x")
    assert [g["id"] for g in await guess_handover.waiting_guesses()] == [old["id"] + 1]


async def outside() -> dict[str, list]:
    async with get_session() as s:
        return {"facts": sorted((await s.execute(text(
                    "SELECT fact_id, version, entity_id, author, derived_from FROM knowledge_facts"))).tuples()),
                "parties": sorted((await s.execute(text("SELECT id, entity_id, name FROM fin_parties"))).tuples()),
                "inbox": sorted((await s.execute(select(
                    InboxItemRow.id, InboxItemRow.counterparty_entity_id))).tuples())}


async def test_merge_moves_links_outside_the_graph_and_undo_returns_them():
    keep, drop, other = await add("K"), await add("D"), await add("X")
    basis = f'[{{"fact_id": "{fact_id(drop, "e1")}", "source": ["vera_chat", "me", "e1", "r"]}}]'
    await add_facts((drop, "e1", "[]"), (keep, "e2", "[]"), (other, "e3", basis),
                    author=entity_key(drop))
    async with get_session() as s:
        await s.execute(text("CREATE TABLE fin_parties (id INTEGER PRIMARY KEY, entity_id BIGINT, name TEXT)"))
        await s.execute(text("INSERT INTO fin_parties VALUES (1, :d, 'a'), (2, :k, 'b')"), {"d": drop, "k": keep})
        s.add_all([InboxItemRow(source_kind="event", source_ref=str(e), counterparty_entity_id=e)
                   for e in (drop, keep)])
    before = await outside()

    done = await apply_merge(keep, [drop], "x", "test")

    after = await outside()
    assert (fact_id(keep, "e1"), 1, entity_key(keep), entity_key(keep), "[]") in after["facts"]
    [derived] = [row for row in after["facts"] if row[0] == fact_id(other, "e3")]
    assert derived[3] == entity_key(keep) and fact_id(keep, "e1") in derived[4]
    assert (done["counts"]["knowledge_facts_moved"], done["counts"]["fin_parties_moved"],
            done["counts"]["inbox_items_moved"]) == (3, 1, 1)
    assert after["parties"] == [(1, keep, "a"), (2, keep, "b")]
    assert {entity for _, entity in after["inbox"]} == {keep}
    await undo(done["audit_id"])
    assert await outside() == before


async def test_the_same_fact_on_both_cards_refuses_the_merge():
    keep, drop = await add("K"), await add("D")
    await add_facts((keep, "e1", "[]"), (drop, "e1", "[]"))
    with pytest.raises(MergeError, match="один и тот же факт"):
        await apply_merge(keep, [drop], "x", "test")
    assert await alive() == {keep, drop}


async def test_undo_in_a_chain_names_the_later_merge():
    a, b, d = await add("A"), await add("B"), await add("D")
    first = await apply_merge(a, [b], "x", "test")
    second = await apply_merge(d, [a], "x", "test")
    with pytest.raises(UndoRefused, match=f"сначала отмените слияние № {second['audit_id']}"):
        await undo(first["audit_id"])
    await undo(second["audit_id"])
    await undo(first["audit_id"])
    assert await alive() == {a, b, d}


async def test_what_the_target_card_got_after_the_merge_stays_with_it():
    keep, drop = await add("K"), await add("D")
    await add_facts((drop, "e1", "[]"), author=entity_key(drop))
    async with get_session() as s:
        s.add(InboxItemRow(source_kind="event", source_ref="1", counterparty_entity_id=drop))
    done = await apply_merge(keep, [drop], "x", "test")

    await add_facts((keep, "e2", "[]"), author=entity_key(keep))
    async with get_session() as s:
        s.add(InboxItemRow(source_kind="event", source_ref="2", counterparty_entity_id=keep))
        # Новая версия перенесённого факта: её событие при отмене вернётся прежнему автору.
        await s.execute(text("UPDATE knowledge_facts SET current = false WHERE fact_id = :id"), {"id": fact_id(keep, "e1")})
        await s.execute(text("INSERT INTO knowledge_facts (fact_id, version, current, event_key, revision, seq, entity_id,"
                             " attribute, value, unit, author, status, derived_from) SELECT fact_id, 2, true, event_key, 'r2', 2, entity_id, attribute,"
                             " 'v2', unit, author, status, derived_from FROM knowledge_facts WHERE fact_id = :id"),
                        {"id": fact_id(keep, "e1")})
    await undo(done["audit_id"])

    async with get_session() as s:
        facts = (await s.execute(text("SELECT fact_id, version, entity_id, author FROM knowledge_facts"))).tuples().all()
        inbox = dict((await s.execute(select(InboxItemRow.source_ref, InboxItemRow.counterparty_entity_id))).tuples().all())
    old, new = entity_key(drop), entity_key(keep)
    assert set(facts) == {(fact_id(drop, "e1"), 1, old, old), (fact_id(drop, "e1"), 2, old, old),
                          (fact_id(keep, "e2"), 1, new, new)}
    assert inbox == {"1": drop, "2": keep}


async def test_undo_refuses_when_the_old_fact_was_written_again():
    keep, drop = await add("K"), await add("D")
    await add_facts((drop, "e1", "[]"))
    done = await apply_merge(keep, [drop], "x", "test")
    await add_facts((drop, "e1", "[]"))
    with pytest.raises(UndoRefused, match="записан заново"):
        await undo(done["audit_id"])
    assert await alive() == {keep}
