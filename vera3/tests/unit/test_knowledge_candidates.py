"""Непроверенное: отдельный список, а не страницы, поиск и контекст моделей. Решение человека через Пульт."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console.pult_operations import OPERATIONS
from dashboard.console.vera import wiki as routes
from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox.policy import record_answer
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.answers import parent_contexts
from vera_shared.knowledge.candidates import FactMoved, NoSuchFact, load_candidates
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.extraction import RULE, UNMARKED_RULE
from vera_shared.knowledge.facts import FactStatus
from vera_shared.knowledge.origins import personal_mark, readable_rows
from vera_shared.knowledge.scope import Reader
from vera_shared.knowledge.wiki import load_wiki
from vera_shared.office.intake_common import office_room
from wiki_kit import NOW, add_entity, add_event, add_fact, knowledge_tables

URL = "/console/api/vera/wiki"
LIST = f"{URL}-candidates"
VERA3 = Path(__file__).resolve().parents[2]


@pytest_asyncio.fixture
async def cafe(sqlite_db) -> int:
    await knowledge_tables()
    return await add_entity("Кафе «Волна»", "organization")


async def _mark(event: int, personal: bool | None) -> None:
    async with get_session() as s:
        s.add(InboxItemRow(source_kind="event", source_ref=str(event), personal=personal, occurred_at=NOW))


async def _named_personal(verdict: int, answered: int) -> None:
    """Диспетчер назвал проект личным, владелец ответил «это личное»: отметка на записи остаётся пустой."""
    async with get_session() as s:
        s.add(InboxItemRow(source_kind="event", source_ref=str(verdict), occurred_at=NOW,
                           kv_receipt={"project": "family"}))
        await record_answer(s, answered, None, "это личное", "О чём это?")


async def _personal_card(event: int) -> None:
    async with get_session() as s:
        s.add(RoomTaskRow(room=office_room(), task_id=f"vera-inbox-{event}", title="t", created_by="dot",
                          personal=True, refs=[{"kind": "event", "ref": str(event)}]))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["proposed", "disputed"])
async def test_the_unverified_is_only_in_its_own_list(cafe, status):
    event = await add_event("e")
    await add_fact(entity_key(cafe), event, "700", key="e", unit="USD", status=status)
    async with client(console_app()) as owner:
        wiki = (await owner.get(URL, params={"q": "700"})).json()
        page = await owner.get(f"{URL}/{entity_key(cafe)}")
        [item] = (await owner.get(LIST)).json()["items"]
    assert (wiki["found"], wiki["total"], wiki["closed"], page.status_code) == (0, 0, 0, 404)
    assert (item["text"], item["topic"], item["version"], item["source"]["event_id"]) == (
        "700 USD", "Кафе «Волна»", 1, event)
    assert item["status"] in ("не проверен", "оспорен")


@pytest.mark.asyncio
async def test_the_rejected_are_listed_apart(cafe):
    await add_fact(entity_key(cafe), await add_event("a"), "ждёт", key="a")
    await add_fact(entity_key(cafe), await add_event("b"), "нет", key="b", status="rejected")
    assert [st.text for st in (await load_candidates()).items] == ["ждёт"]
    assert [st.text for st in (await load_candidates(rejected=True)).items] == ["нет"]
    assert (await load_wiki()).topics == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["proposed", "confirmed"])
async def test_an_answer_is_closed_together_with_its_question(cafe, status):
    topic = entity_key(cafe)
    for key, question_status, gone in (("ok", "done", False), ("hid", "hidden", False), ("gone", "done", True)):
        asked = await add_event(f"q-{key}", "Едем?", status=question_status)
        await add_fact(topic, asked, "x", key=f"q-{key}", status="superseded", retracted=gone)
        await add_fact(topic, await add_event(key), key, key=key, status=status, question=f"q-{key}")
    shown = ({st.text for st in (await load_candidates()).items} if status == "proposed"
             else {st.text for t in (await load_wiki()).topics for st in t.statements})
    closed = (await load_candidates()).closed if status == "proposed" else (await load_wiki()).closed
    assert (shown, closed) == ({"ok"}, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["proposed", "confirmed"])
async def test_what_became_personal_is_closed_everywhere(cafe, status):
    for topic, key, mark in (("project:veranda", "p", True), (entity_key(cafe), "own", True),
                             (entity_key(cafe), "undecided", None), (entity_key(cafe), "cleared", False)):
        event = await add_event(key)
        await add_fact(topic, event, key, key=key, status=status)
        await _mark(event, mark)
    family = await add_event("fam")
    await add_fact("project:veranda", family, "fam", key="fam", status=status)
    async with get_session() as s:
        (await s.get(EventRow, family)).project = "family"
    found = ({st.text for st in (await load_candidates()).items} if status == "proposed"
             else {st.text for t in (await load_wiki()).topics for st in t.statements})
    assert found == {"cleared"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["proposed", "confirmed"])
async def test_only_the_rules_cycle_fact_survives_an_empty_mark(cafe, status):
    """Без отметки виден факт цикла правил; факт модели и прохода по истории — нет."""
    for key, rule, run, mark in (("pilot", UNMARKED_RULE, None, None), ("history", RULE, 7, None),
                                 ("model-cycle", RULE, None, None), ("model", None, None, None),
                                 ("own", UNMARKED_RULE, None, True), ("carded", UNMARKED_RULE, None, None)):
        event = await add_event(key)
        await add_fact(entity_key(cafe), event, key, key=key, status=status)
        await _mark(event, mark)
        async with get_session() as s:
            await s.execute(text("UPDATE knowledge_facts SET rule = :rule, run_id = :run WHERE value = :key"),
                            {"rule": rule, "run": run, "key": key})
        if key == "carded":
            await _personal_card(event)
    found = ({st.text for st in (await load_candidates()).items} if status == "proposed"
             else {st.text for t in (await load_wiki()).topics for st in t.statements})
    assert found == {"pilot"}


@pytest.mark.asyncio
async def test_an_unmarked_record_is_work_for_parsing_only(cafe):
    """Решение владельца 27.12.2026: цикл правил берёт запись без отметки, остальные читатели — нет."""
    unmarked, personal, cleared, carded = [await add_event(key) for key in ("u", "p", "c", "card")]
    for event, mark in ((unmarked, None), (personal, True), (cleared, False), (carded, None)):
        await _mark(event, mark)
    await _personal_card(carded)
    verdict, answered = await add_event("v"), await add_event("ans")
    await _named_personal(verdict, answered)
    events = [unmarked, personal, cleared, carded, verdict, answered]
    async with get_session() as s:
        parsing = await load_contexts(s, events, unmarked_is_work=True)
        strict = await load_contexts(s, events)
        readable = await readable_rows(s, events, Reader.OWNER, await load_accounts(s))
    assert [parsing[event].private for event in events] == [False, True, False, True, True, True]
    # строгий режим прежний: у события без отметки и без Входящих ответ владельца он не читает
    assert [strict[event].private for event in events] == [True, True, False, True, True, False]
    assert personal_mark(None, None) is None and readable <= set(events)


@pytest.mark.asyncio
async def test_a_question_is_closed_by_what_stands_next_to_it(cafe):
    """Отметка «рабочее» не открывает вопрос личной карточки; пустая отметка вопроса остаётся личной."""
    carded, cleared, unmarked, unfiled = [await add_event(key) for key in ("card", "c", "u", "none")]
    for event, mark in ((carded, False), (cleared, False), (unmarked, None)):
        await _mark(event, mark)
    await _personal_card(carded)
    await _personal_card(unfiled)
    events = [carded, cleared, unmarked, unfiled]
    async with get_session() as s:
        contexts = await parent_contexts(s, events)
    assert [contexts[event].private for event in events] == [True, False, True, True]


@pytest.mark.asyncio
async def test_other_readers_see_no_candidates(cafe):
    await add_fact(entity_key(cafe), await add_event("e"), "x", key="e")
    for reader in (Reader.WORK, Reader.DEVELOPER, Reader.UNKNOWN):
        assert (await load_candidates(reader=reader)).items == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "code"), [
    (FactStatus.CONFIRMED, 200), (FactMoved("x"), 409), (NoSuchFact("x"), 404)])
async def test_the_verdict_route(cafe, monkeypatch, result, code):
    seen = []

    async def decide(*args):
        seen.append(args)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(routes, "decide", decide)
    body = {"fact": "f1", "version": 2, "confirm": True}
    async with client(console_app()) as owner:
        answer = await owner.post(LIST, json=body)
        foreign = await owner.post(LIST, json=body, headers={"Origin": "https://evil.example"})
        broken = await owner.post(LIST, json={**body, "extra": 1})
    assert (answer.status_code, foreign.status_code, broken.status_code) == (code, 403, 422)
    assert seen == [("f1", 2, True, "console")]


def test_agents_get_no_wiki_routes():
    assert not [op for op in OPERATIONS if "wiki" in op]


def test_nobody_else_reads_facts():
    """Новый читатель обязан решить, что делать с непроверенным: пусть сначала попадёт в этот список."""
    allowed = {"graph/merge_outside.py", "graph/outside_refs.py", *(f"knowledge/{name}.py" for name in (
        "facts_repo", "facts_report", "candidates", "processing", "stats", "wiki_repo"))}
    query = re.compile(r"(?:FROM|JOIN|UPDATE|INTO)\s+knowledge_facts\b")
    found = {path.relative_to(VERA3 / "shared" / "vera_shared").as_posix() if "vera_shared" in path.parts else path.name
             for root in ("shared", "services") for path in (VERA3 / root).rglob("*.py")
             if query.search(path.read_text(encoding="utf-8"))}
    assert found == allowed
