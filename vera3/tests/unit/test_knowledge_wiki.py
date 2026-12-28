"""Wiki: каждый факт с доступным источником, остальное посчитано, а не показано."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
from console_kit import client, console_app
from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.knowledge.entity_keys import (
    entity_key,
    entity_of,
    is_topic_key,
    project_topic,
)
from vera_shared.knowledge.scope import Reader
from vera_shared.knowledge.wiki import load_wiki, matching
from wiki_kit import add_entity, add_event, add_fact, add_relation, knowledge_tables

URL = "/console/api/vera/wiki"
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def base(sqlite_db) -> SimpleNamespace:
    await knowledge_tables()
    return SimpleNamespace(anna=await add_entity("Анна Примерова"), boris=await add_entity("Борис Образцов"),
                           cafe=await add_entity("Кафе «Волна»", "organization"))


async def test_topic_keys_have_one_format():
    assert is_topic_key(entity_key(7)) and is_topic_key(project_topic(" Veranda "))
    assert entity_of(entity_key(7)) == 7 and entity_of("project:veranda") is None
    assert not any(is_topic_key(bad) for bad in ("7", "entity:", "entity:0", "entity:x", "project:", "person:1"))


async def test_a_relation_is_a_fact_on_both_pages(base):
    event = await add_event("a")
    await add_relation(base.anna, base.boris, event, "Анна руководит Борисом", predicate="boss_of")
    async with client(console_app()) as owner:
        page = (await owner.get(f"{URL}/{entity_key(base.anna)}")).json()
        other = (await owner.get(f"{URL}/{entity_key(base.boris)}")).json()
    [mine], [his] = page["items"], other["items"]
    assert (mine["label"], mine["other"]["title"]) == ("Подчинённый", "Борис Образцов")
    assert (his["label"], his["other"]["title"]) == ("Начальник", "Анна Примерова")
    assert mine["source"]["event_id"] == his["source"]["event_id"] == event
    assert mine["text"] == "Анна руководит Борисом" and mine["status"] is None


async def test_facts_without_a_readable_source_are_counted_not_shown(base):
    good = await add_event("good")
    await add_relation(base.anna, base.boris, good, "видно")
    await add_relation(base.anna, base.cafe, None, "без события", predicate="works_at")
    await add_relation(base.boris, base.cafe, await add_event("hidden", status="hidden"), "скрыто", predicate="works_at")
    await add_relation(base.cafe, base.boris, await add_event("closed", source="gmail", account="x@example.org"),
                       "закрытый ящик", predicate="client_of")
    await add_relation(base.cafe, base.anna, good, "прошлое", predicate="vendor_of", current=False)
    wiki = await load_wiki()
    assert {st.text for topic in wiki.topics for st in topic.statements} == {"видно"}
    assert (wiki.unsourced, wiki.closed) == (1, 2)
    assert {topic.title for topic in wiki.topics} == {"Анна Примерова", "Борис Образцов"}


async def test_knowledge_facts_need_the_same_revision_and_no_retraction(base):
    topic = entity_key(base.cafe)
    await add_fact(topic, await add_event("ok"), "120", key="ok", unit="USD", status="confirmed")
    await add_fact("project:veranda", await add_event("p"), "Открываемся в мае", key="p", attribute="решение",
                   status="confirmed")
    await add_fact(topic, await add_event("old"), "прежнее", key="old", event_revision="r2", status="confirmed")
    await add_fact(topic, await add_event("gone"), "отозвано", key="gone", retracted=True, status="confirmed")
    await add_fact(topic, await add_event("sup"), "заменено", key="sup", status="superseded")
    await add_fact(topic, await add_event("derived"), "вывод", key="derived", derived='[{"fact_id": "x"}]',
                   status="confirmed")
    await add_fact(entity_key(999), await add_event("merged"), "о карточке, которой нет", key="merged",
                   status="confirmed")
    async with client(console_app()) as owner:
        listing = (await owner.get(URL)).json()
        [item] = (await owner.get(f"{URL}/{topic}")).json()["items"]
    assert (item["text"], item["status"], item["other"]) == ("120 USD", "подтверждён", None)
    assert {t["title"] for t in listing["topics"]} == {"Кафе «Волна»", "veranda"}
    assert listing["closed"] == 3


async def test_other_readers_get_nothing_from_a_page_built_for_the_owner(base):
    await add_relation(base.anna, base.boris, await add_event("a"), "видно")
    for reader in (Reader.WORK, Reader.DEVELOPER, Reader.UNKNOWN):
        assert (await load_wiki(reader)).topics == ()


async def test_search_by_name_goes_before_search_in_facts(base):
    await add_relation(base.anna, base.boris, await add_event("a", days=3), "вместе ведут волну заказов")
    await add_relation(base.boris, base.cafe, await add_event("b"), "оформляет витрину", predicate="works_at")
    wiki = await load_wiki()
    found = matching(wiki, "волн")
    assert found[0][0].title == "Кафе «Волна»" and found[0][1] is None
    assert all(hit is not None for _, hit in found[1:]) and len(found) == 3
    assert [t.title for t, _ in matching(wiki, "", "organization")] == ["Кафе «Волна»"]
    assert matching(wiki, "нет такого") == []


async def test_pages_of_fifty_and_honest_404(base):
    for n in range(51):
        other = await add_entity(f"Человек {n:02}")
        await add_relation(base.anna, other, await add_event(f"e{n}", days=n), f"факт {n}")
    async with client(console_app()) as owner:
        first = (await owner.get(f"{URL}/{entity_key(base.anna)}")).json()
        last = (await owner.get(f"{URL}/{entity_key(base.anna)}", params={"offset": first["next_offset"]})).json()
        topics = (await owner.get(URL)).json()
        for missing in ("entity:999999", "entity:0", "чужое"):
            assert (await owner.get(f"{URL}/{missing}")).status_code == 404
    assert (first["facts"], len(first["items"]), len(last["items"]), last["next_offset"]) == (51, 50, 1, None)
    assert (topics["found"], topics["next_offset"]) == (52, 50)


async def test_an_empty_base_gives_an_empty_list(sqlite_db):
    await knowledge_tables()
    async with client(console_app()) as owner:
        body = (await owner.get(URL)).json()
    assert body == {"topics": [], "found": 0, "total": 0, "next_offset": None, "kinds": [], "unsourced": 0, "closed": 0}


async def test_a_confirmed_fact_is_shown_and_found_by_its_attribute_and_unit(base):
    topic = entity_key(base.cafe)
    await add_fact(topic, await add_event("d"), "700", key="d", unit="USD", attribute="аренда", status="confirmed")
    async with client(console_app()) as owner:
        [item] = (await owner.get(f"{URL}/{topic}")).json()["items"]
        found = [(await owner.get(URL, params={"q": q})).json()["found"] for q in ("аренда", "usd", "vnd")]
    assert item["status"] == "подтверждён" and found == [1, 1, 0]


async def test_a_superseded_event_and_a_disabled_mailbox_close_their_facts(base):
    async with get_session() as s:
        s.add(GmailAccountRow(email="box@example.org", refresh_token_enc="x", is_active=False))
    await add_relation(base.anna, base.boris, await add_event("s", status="superseded"), "заменено")
    await add_relation(base.anna, base.cafe, await add_event("m", source="gmail", account="box@example.org"),
                       "ящик выключен", predicate="works_at")
    wiki = await load_wiki()
    assert (wiki.topics, wiki.closed) == ((), 2)


async def test_a_secret_in_a_fact_is_masked(base):
    await add_relation(base.anna, base.boris, await add_event("a"), "пароль: Qwerty-98765-zxc")
    async with client(console_app()) as owner:
        body = (await owner.get(f"{URL}/{entity_key(base.anna)}")).text
    assert "Qwerty-98765" not in body


async def test_groups_and_supergroups_are_one_kind(base):
    group, big = await add_entity("Чат смены", "group"), await add_entity("Большой чат", "supergroup")
    await add_relation(group, big, await add_event("a"), "видно")
    async with client(console_app()) as owner:
        body = (await owner.get(URL, params={"kind": "group"})).json()
    assert body["found"] == 2 and body["kinds"] == [{"key": "group", "label": "Группы"}]


async def test_queue_status_is_owner_only_and_numeric(sqlite_db):
    path = URL + "-queue-status"
    app = console_app()
    # Таблицы ещё нет: запрос без входа должен остановиться до обращения к очереди.
    async with client(app, signed_in=False) as stranger:
        assert (await stranger.get(path)).status_code == 401
    async with sqlite_db() as s:
        await s.execute(text("CREATE TABLE knowledge_queue (status TEXT, reason TEXT)"))
    zero = dict.fromkeys(("total", "pending", "processing", "done", "skipped", "failed"), 0)
    async with client(app) as owner:
        empty = await owner.get(path)
        assert empty.status_code == 200 and empty.json() == zero
        async with sqlite_db() as s:
            await s.execute(text("INSERT INTO knowledge_queue VALUES ('pending', 'private'),"
                                 " ('pending', 'private'), ('processing', 'private'),"
                                 " ('done', 'private'), ('skipped', 'private'), ('failed', 'private')"))
        response = await owner.get(path)
        assert response.status_code == 200
        assert response.json() == {"total": 6, "pending": 2, "processing": 1, "done": 1,
                                   "skipped": 1, "failed": 1}
        assert all(type(value) is int for value in response.json().values())
