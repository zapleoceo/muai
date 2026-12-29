"""Разделы Wiki и записи в них: подтверждение, источник, версии, дубли, личное и роли. Только выдуманные данные."""
from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace

import pytest
import pytest_asyncio
from console_kit import client, console_app
from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.knowledge import notes_repo as repo
from vera_shared.knowledge.entity_keys import entity_key, project_topic
from vera_shared.knowledge.notes import (
    Actor,
    Conflict,
    Duplicate,
    Kind,
    NoteError,
    NotFound,
    Refused,
    Source,
    SourceIn,
    Stale,
    dedupe_key,
)
from vera_shared.knowledge.scope import Reader
from wiki_kit import add_entity, add_event, add_owner_person, knowledge_tables

pytestmark = pytest.mark.asyncio
URL = "/console/api/vera/wiki"
DOT =Actor("dot", Reader.PERSONAL_AGENT)
OWNER = Actor("owner", Reader.OWNER)
SAID = SourceIn(Source.OWNER_STATEMENT, None, "разговор с DOT, синтетический пример")
TITLE = "Личный разговор / заметки"
BODY = "Синтетическая запись для проверки"


@pytest_asyncio.fixture
async def base(sqlite_db, monkeypatch) -> SimpleNamespace:
    await knowledge_tables()
    return SimpleNamespace(person=await add_owner_person(monkeypatch),
                           org=await add_entity("Кафе «Волна»", "organization"))


async def section(base, personal: bool = True, title: str = TITLE):
    async with get_session() as s:
        return (await repo.create_section(s, DOT, entity_key(base.person), title, personal=personal,
                                          confirmed=True))[0]


async def note(sec, kind: str = "fact", body: str = BODY, source: SourceIn = SAID):
    async with get_session() as s:
        return await repo.add_note(s, DOT, sec.id, kind, body, source, confirmed=True)


async def read(actor: Actor, key: str):
    async with get_session() as s:
        return await repo.sections_of(s, actor, key)


async def test_the_personal_mark_is_stated_before_anything_is_written(base):
    async with get_session() as s:
        for bad in ({"personal": None, "confirmed": True}, {"personal": True, "confirmed": False}):
            with pytest.raises(NoteError):
                await repo.create_section(s, DOT, entity_key(base.person), TITLE, **bad)
        with pytest.raises(NoteError, match="card"):  # a personal section belongs to a person
            await repo.create_section(s, DOT, entity_key(base.org), TITLE, personal=True, confirmed=True)
        with pytest.raises(NotFound):
            await repo.create_section(s, DOT, entity_key(base.person + 99), TITLE, personal=True, confirmed=True)
    assert await read(DOT, entity_key(base.person)) == []


async def test_a_section_is_created_once_and_its_mark_does_not_change(base):
    first = await section(base)
    async with get_session() as s:
        again, created = await repo.create_section(s, DOT, entity_key(base.person), "  личный РАЗГОВОР / заметки ",
                                                   personal=True, confirmed=True)
        assert (again.id, created) == (first.id, False)
        with pytest.raises(Conflict):
            await repo.create_section(s, DOT, entity_key(base.person), TITLE, personal=False, confirmed=True)
        shared, made = await repo.create_section(s, DOT, project_topic("veranda"), "Договорённости",
                                                 personal=False, confirmed=True)
    assert made and not shared.personal and first.personal


async def test_personal_section_requires_the_owner_person_and_closes_when_the_alias_moves(base):
    other = await add_entity("Другой человек")
    async with get_session() as s:
        with pytest.raises(NoteError, match="verified owner's person card"):
            await repo.create_section(s, DOT, entity_key(other), TITLE, personal=True, confirmed=True)
        public, _ = await repo.create_section(s, DOT, entity_key(other), TITLE, personal=False, confirmed=True)
    private = await section(base)
    written = await note(private)
    async with get_session() as s:
        await s.execute(text("UPDATE entity_aliases SET entity_id = :new WHERE entity_id = :old"),
                        {"new": other, "old": base.person})
    assert await read(OWNER, entity_key(base.person)) == []
    async with get_session() as s:
        assert await repo.section_topics(s, DOT) == {public.topic_key: 1}
        assert await repo.search_notes(s, DOT, "синтетическая запись") == []
        with pytest.raises(NotFound):
            await repo.history(s, DOT, written.note_id)
        with pytest.raises(NotFound):
            await repo.add_note(s, DOT, private.id, "note", "Ещё", SAID, confirmed=True)


async def test_note_round_trip_keeps_kind_source_and_a_journal_without_text(base):
    sec = await section(base)
    added = await note(sec, "hypothesis")
    [view] = await read(OWNER, entity_key(base.person))
    [found] = view.notes
    assert (found.note_id, found.kind, found.version, found.text) == (added.note_id, Kind.HYPOTHESIS, 1, BODY)
    assert found.source == {"kind": "owner_statement", "label": SAID.label}
    async with get_session() as s:
        rows = (await s.execute(text("SELECT actor, action, note_id, version FROM wiki_journal ORDER BY id"))).all()
    assert [(r[0], r[1]) for r in rows] == [("dot", "section_create"), ("dot", "note_add")]
    assert BODY not in repr(rows) and SAID.label not in repr(rows)


async def test_a_confirmed_note_needs_a_source(base):
    sec = await section(base)
    async with get_session() as s:
        with pytest.raises(NoteError, match="confirm"):
            await repo.add_note(s, DOT, sec.id, "note", BODY, SAID, confirmed=False)
        for bad in (SourceIn(Source.EVENT, None), SourceIn(Source.OWNER_STATEMENT, None, "  ")):
            with pytest.raises(NoteError):
                await repo.add_note(s, DOT, sec.id, "note", BODY, bad, confirmed=True)
        with pytest.raises(NotFound):  # an event that does not exist is no source
            await repo.add_note(s, DOT, sec.id, "note", BODY, SourceIn(Source.EVENT, 9999), confirmed=True)
        with pytest.raises(NoteError, match="kind"):
            await repo.add_note(s, DOT, sec.id, "memory", BODY, SAID, confirmed=True)
    assert (await read(DOT, entity_key(base.person)))[0].notes == ()


async def test_the_same_text_is_not_written_twice_but_a_hypothesis_is_not_a_fact(base):
    sec = await section(base)
    first = await note(sec, "fact", "Любит кофе")
    async with get_session() as s:
        with pytest.raises(Duplicate) as caught:
            await repo.add_note(s, DOT, sec.id, "fact", "  любит   КОФЕ ", SAID, confirmed=True)
    assert caught.value.note_id == first.note_id
    other = await note(sec, "hypothesis", "Любит кофе")
    assert other.note_id != first.note_id
    assert dedupe_key(Kind.FACT, "a", SAID) != dedupe_key(Kind.NOTE, "a", SAID)


async def test_an_edit_is_a_new_version_and_a_stale_one_is_refused(base):
    sec = await section(base)
    first = await note(sec)
    async with get_session() as s:
        second = await repo.edit_note(s, DOT, first.note_id, 1, "Новая формулировка", confirmed=True,
                                      reason="уточнил человек")
    assert (second.version, second.text) == (2, "Новая формулировка") and second.source == first.source
    async with get_session() as s:
        with pytest.raises(Stale):
            await repo.edit_note(s, DOT, first.note_id, 1, "Правка по старой версии", confirmed=True, reason=None)
        with pytest.raises(NoteError, match="confirm"):
            await repo.edit_note(s, DOT, first.note_id, 2, "Без подтверждения", confirmed=False, reason=None)
        history = await repo.history(s, OWNER, first.note_id)
    assert [(v["version"], v["text"], v["reason"]) for v in history["versions"]] == [
        (1, BODY, None), (2, "Новая формулировка", "уточнил человек")]
    assert [(j["action"], j["version"]) for j in history["journal"]] == [("note_add", 1), ("note_edit", 2)]


async def test_an_edit_cannot_copy_another_active_note(base):
    sec = await section(base)
    one, two = await note(sec, body="Первое"), await note(sec, body="Второе")
    async with get_session() as s:
        with pytest.raises(Duplicate) as caught:
            await repo.edit_note(s, DOT, two.note_id, 1, "первое", confirmed=True, reason=None)
    assert caught.value.note_id == one.note_id


async def test_retraction_hides_the_note_but_keeps_history(base):
    sec = await section(base)
    first = await note(sec)
    async with get_session() as s:
        with pytest.raises(NoteError, match="reason"):
            await repo.retract_note(s, DOT, first.note_id, 1, confirmed=True, reason=" ")
        await repo.retract_note(s, DOT, first.note_id, 1, confirmed=True, reason="человек передумал")
        with pytest.raises(Conflict):
            await repo.edit_note(s, DOT, first.note_id, 2, "Снова", confirmed=True, reason=None)
        assert await repo.search_notes(s, OWNER, "запись") == []
        history = await repo.history(s, OWNER, first.note_id)
    assert (await read(OWNER, entity_key(base.person)))[0].notes == ()
    assert [v["status"] for v in history["versions"]] == ["active", "retracted"]
    assert history["versions"][1]["reason"] == "человек передумал" and history["versions"][0]["text"] == BODY
    assert (await note(sec)).version == 1  # the freed text may be written again, as a new note


async def test_retraction_of_hidden_source_does_not_write_a_version_or_journal(base):
    event = await add_event("source")
    added = await note(await section(base), source=SourceIn(Source.EVENT, event))
    async with get_session() as s:
        await s.execute(text("UPDATE events SET triage_status = 'hidden' WHERE id = :id"), {"id": event})
    async with get_session() as s:
        with pytest.raises(NotFound, match="source event is not available"):
            await repo.retract_note(s, DOT, added.note_id, 1, confirmed=True, reason="неактуально")
        history = await repo.history(s, DOT, added.note_id)
    assert [(v["version"], v["status"]) for v in history["versions"]] == [(1, "active")]
    assert [(j["action"], j["version"]) for j in history["journal"]] == [("note_add", 1)]


async def test_roles_without_the_right_get_nothing(base):
    sec = await section(base)
    written = await note(sec)
    for reader in (Reader.WORK, Reader.DEVELOPER, Reader.UNKNOWN):
        actor = Actor("someone", reader)
        async with get_session() as s:
            for call in (repo.sections_of(s, actor, entity_key(base.person)), repo.section_topics(s, actor),
                         repo.search_notes(s, actor, "запись"), repo.history(s, actor, written.note_id),
                         repo.add_note(s, actor, sec.id, "note", "Чужая", SAID, confirmed=True),
                         repo.edit_note(s, actor, written.note_id, 1, "Чужая", confirmed=True, reason=None),
                         repo.retract_note(s, actor, written.note_id, 1, confirmed=True, reason="нет"),
                         repo.create_section(s, actor, entity_key(base.person), "Другой", personal=True,
                                             confirmed=True)):
                with pytest.raises(Refused):
                    await call
    assert (await read(DOT, entity_key(base.person)))[0].notes[0].version == 1  # nothing was touched


async def test_the_source_is_checked_again_on_every_read(base):
    event = await add_event("source")
    sec = await section(base)
    added = await note(sec, source=SourceIn(Source.EVENT, event))
    [view] = await read(DOT, entity_key(base.person))
    assert view.notes[0].source["event_id"] == event and view.notes[0].source["source"] == "vera_chat"
    async with get_session() as s:
        await s.execute(text("UPDATE events SET triage_status = 'hidden' WHERE id = :id"), {"id": event})
    [view] = await read(DOT, entity_key(base.person))
    assert view.notes == () and view.closed == 1
    async with get_session() as s:
        assert await repo.search_notes(s, DOT, "запись") == []
        history = await repo.history(s, OWNER, added.note_id)
        with pytest.raises(NotFound):  # a closed source cannot be kept by an edit that names none
            await repo.edit_note(s, DOT, added.note_id, 1, "Новый текст", confirmed=True, reason=None)
        with pytest.raises(NotFound):
            await repo.add_note(s, DOT, sec.id, "note", "Ещё", SourceIn(Source.EVENT, event), confirmed=True)
    assert history["versions"][0]["text"] is None and history["versions"][0]["source"]["closed"] is True


async def test_edited_event_closes_note_and_its_history_reason(base):
    event = await add_event("source")
    sec = await section(base)
    added = await note(sec, source=SourceIn(Source.EVENT, event))
    async with get_session() as s:
        await repo.edit_note(s, DOT, added.note_id, 1, BODY, confirmed=True, reason=BODY)
        await s.execute(text("UPDATE events SET content_text = 'Изменённый источник' WHERE id = :id"), {"id": event})

    [view] = await read(DOT, entity_key(base.person))
    assert view.notes == () and view.closed == 1
    async with get_session() as s:
        assert await repo.search_notes(s, DOT, "запись") == []
        versions = (await repo.history(s, OWNER, added.note_id))["versions"]
        assert len(versions) == 2
        assert all(v["text"] is None and v["reason"] is None and v["source"]["closed"] for v in versions)
        with pytest.raises(NotFound):
            await repo.edit_note(s, DOT, added.note_id, 2, "Новый текст", confirmed=True, reason=None)


async def test_legacy_event_link_stays_closed_after_explicitly_sourcing_new_version(base):
    event = await add_event("source")
    sec = await section(base)
    added = await note(sec, source=SourceIn(Source.EVENT, event))
    async with get_session() as s:
        await s.execute(text("UPDATE wiki_note_versions SET source_event_fingerprint = NULL WHERE note_id = :id"),
                        {"id": added.note_id})
        assert (await repo.history(s, OWNER, added.note_id))["versions"][0]["text"] is None
        with pytest.raises(NotFound):
            await repo.edit_note(s, DOT, added.note_id, 1, "Новый текст", confirmed=True, reason=None)
        new = await repo.edit_note(s, DOT, added.note_id, 1, "Новый текст", confirmed=True, reason=None,
                                   source=SourceIn(Source.EVENT, event))
        versions = (await repo.history(s, OWNER, added.note_id))["versions"]
        assert [v["text"] for v in versions] == [None, new.text]


async def test_add_with_edited_source_creates_independent_note_and_exact_repeat_is_idempotent(base):
    sec = await section(base)
    event = await add_event("source")
    source = SourceIn(Source.EVENT, event)
    old = await note(sec, source=source)
    async with get_session() as s:
        await s.execute(text("UPDATE events SET content_text = 'Другая ревизия' WHERE id = :id"), {"id": event})

    current = await note(sec, source=source)
    assert current.note_id != old.note_id
    async with get_session() as s:
        with pytest.raises(Duplicate) as caught:
            await repo.add_note(s, DOT, sec.id, "fact", BODY, source, confirmed=True)
    assert caught.value.note_id == current.note_id
    [view] = await read(DOT, entity_key(base.person))
    assert view.notes == (current,) and view.closed == 1


async def test_edit_with_legacy_closed_collision_only_dedupes_against_current_source(base):
    sec = await section(base)
    event = await add_event("source")
    source = SourceIn(Source.EVENT, event)
    legacy = await note(sec, source=source)
    current = await note(sec, body="Другая формулировка", source=source)
    legacy_key = sha256(f"fact\n{BODY.casefold()}".encode()).hexdigest()[:40]
    async with get_session() as s:
        await s.execute(text("UPDATE wiki_note_versions SET source_event_fingerprint = NULL WHERE note_id = :id"),
                        {"id": legacy.note_id})
        await s.execute(text("UPDATE wiki_notes SET dedupe = :key WHERE note_id = :id"),
                        {"key": legacy_key, "id": legacy.note_id})
        edited = await repo.edit_note(s, DOT, current.note_id, 1, BODY, confirmed=True, reason=None)
    assert edited.note_id == current.note_id and edited.version == 2
    async with get_session() as s:
        with pytest.raises(Duplicate) as caught:
            await repo.add_note(s, DOT, sec.id, "fact", BODY, source, confirmed=True)
    assert caught.value.note_id == edited.note_id
    [view] = await read(DOT, entity_key(base.person))
    assert view.notes == (edited,) and view.closed == 1


async def test_a_personal_section_closes_when_its_person_card_is_not_a_person(base):
    sec = await section(base)
    await note(sec)
    async with get_session() as s:
        await s.execute(text("UPDATE entities SET type = 'organization' WHERE id = :id"), {"id": base.person})
    assert await read(OWNER, entity_key(base.person)) == []
    async with get_session() as s:
        assert await repo.section_topics(s, OWNER) == {}
        with pytest.raises(NotFound):
            await repo.add_note(s, DOT, sec.id, "note", "Ещё", SAID, confirmed=True)


async def test_the_person_page_shows_the_section_with_its_mark_and_source(base):
    sec = await section(base)
    await note(sec, "hypothesis", "Предположение для проверки")
    async with client(console_app()) as owner:
        page = (await owner.get(f"{URL}/{entity_key(base.person)}")).json()
        listing = (await owner.get(URL)).json()
    assert page["title"] == "Анна Примерова" and page["items"] == [] and page["sections"][0]["personal"] is True
    [shown] = page["sections"][0]["notes"]
    assert (shown["kind"], shown["version"], shown["text"]) == ("гипотеза", 1, "Предположение для проверки")
    assert shown["source"] == {"label": SAID.label}
    assert [(t["key"], t["sections"]) for t in listing["topics"]] == [(entity_key(base.person), 1)]
    assert listing["total"] == 1


async def test_search_finds_every_word_in_readable_sections_only(base):
    sec = await section(base)
    await note(sec, "note", "Любит чай с лимоном")
    other = await section(base, personal=False, title="Общее")
    await note(other, "fact", "Живёт рядом с офисом")
    async with get_session() as s:
        both = await repo.search_notes(s, DOT, "чай лимон")
        none = await repo.search_notes(s, DOT, "чай офис")
        with pytest.raises(NoteError):
            await repo.search_notes(s, DOT, "  ")
    assert [(h["section"], h["personal"], h["note"].text) for h in both] == [(TITLE, True, "Любит чай с лимоном")]
    assert none == []
