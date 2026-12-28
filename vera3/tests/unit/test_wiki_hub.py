"""Wiki в хабе: приёмка на выдуманном личном примере через настоящий путь `/mcp/wiki-hub`."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, update
from telegram_duet_support import MCP_HEADERS, synthetic_app
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.hub import wiki as hub
from vera_shared.knowledge.entity_keys import entity_key
from wiki_kit import add_event, add_owner_person, knowledge_tables

pytestmark = pytest.mark.asyncio
HUB_TOKEN = "h" * 40
PATH = hub.HUB_PATH
TITLE = "Личный разговор / заметки"
SECRET_TEXT = "синтетическая личная запись номер один"


def headers(agent="dot", token=HUB_TOKEN):
    out = {**MCP_HEADERS, "Authorization": "Bearer " + token}
    if agent:
        out["X-Vera-Hub-Agent"] = agent
    return out


async def seed(*agents, on=True, allow=("*",)):
    async with get_session() as db:
        db.add(HubUpstreamRow(project="vera", slug="wiki", title="w", transport="http",
                              url="http://mcp:8000" + PATH, auth_kind="bearer", enabled=on))
        for name in agents:
            db.add(HubAgentRow(name=name, token_hash=name.ljust(64, "0"), token_prefix="t",
                               allow=list(allow), enabled=True))


async def rpc(a, method="tools/list", agent="dot", token=HUB_TOKEN, **params):
    return await a.post(PATH, headers=headers(agent, token),
                        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


async def call(a, name, agent="dot", **args):
    return await rpc(a, "tools/call", agent, name=name, arguments=args)


def result(response):
    return response.json()["result"]


def payload(response):
    data = result(response)
    assert not data.get("isError"), data
    return data.get("structuredContent") or json.loads(data["content"][0]["text"])


def refused(response):
    return response.status_code == 403 or result(response)["isError"] is True


@asynccontextmanager
async def wiki_app(monkeypatch):
    await knowledge_tables()
    async with synthetic_app(monkeypatch) as public:
        monkeypatch.setenv("ROOM_TOKENS", "other:" + "r" * 40 + ",hub:" + HUB_TOKEN)
        yield public


async def open_section(app, person, agent="dot"):
    return payload(await call(app, "wiki_section_create", agent, topic_key=entity_key(person), title=TITLE,
                              personal=True, confirmed=True))


async def test_the_connector_lists_exactly_its_tools_and_marks_writes(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        await seed("dot", "claude-duet")
        for agent in ("dot", "claude-duet"):
            listed = result(await rpc(app, agent=agent))["tools"]
            assert sorted(t["name"] for t in listed) == sorted(hub.TOOLS)
            by_name = {t["name"]: t["annotations"] for t in listed}
            assert all(by_name[name]["readOnlyHint"] for name in ("wiki_topics", "wiki_topic", "wiki_search",
                                                                  "wiki_note_history"))
            assert not any(by_name[name]["readOnlyHint"] for name in ("wiki_section_create", "wiki_note_add",
                                                                     "wiki_note_edit", "wiki_note_retract"))
        for name in ("wiki_sql", "wiki_delete", "wiki_remember"):
            assert result(await call(app, name))["isError"] is True


async def test_synthetic_personal_example_end_to_end(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        person = await add_owner_person(monkeypatch)
        await seed("dot", "claude-duet")
        section = await open_section(app, person)
        assert section["created"] and section["personal"] is True and section["title"] == TITLE
        again = await open_section(app, person, "claude-duet")
        assert again["created"] is False and again["section_id"] == section["section_id"]

        added = payload(await call(app, "wiki_note_add", section_id=section["section_id"], kind="note",
                                   text=SECRET_TEXT, confirmed=True, source_label="разговор с DOT, синтетика"))
        assert added["created"] and added["kind"] == "note" and added["version"] == 1
        assert added["source"] == {"kind": "owner_statement", "label": "разговор с DOT, синтетика"}
        twice = payload(await call(app, "wiki_note_add", section_id=section["section_id"], kind="note",
                                    text=SECRET_TEXT.upper(), confirmed=True, source_label="разговор с DOT, синтетика"))
        assert twice == {"created": False, "duplicate_of": added["note_id"]}

        page = payload(await call(app, "wiki_topic", key=entity_key(person)))
        [shown] = page["sections"]
        assert shown["personal"] is True and [n["text"] for n in shown["notes"]] == [SECRET_TEXT]
        listed = payload(await call(app, "wiki_topics", query="Анна"))["topics"]
        assert [(t["key"], t["sections"], t["facts"]) for t in listed] == [(entity_key(person), 1, 0)]
        found = payload(await call(app, "wiki_search", agent="claude-duet", query="личная запись"))["notes"]
        assert [n["note_id"] for n in found] == [added["note_id"]]

        edited = payload(await call(app, "wiki_note_edit", note_id=added["note_id"], expected_version=1,
                                    text=SECRET_TEXT + " (уточнено)", confirmed=True, reason="уточнил человек"))
        assert edited["updated"] and edited["version"] == 2 and edited["source"] == added["source"]
        stale = result(await call(app, "wiki_note_edit", note_id=added["note_id"], expected_version=1,
                                  text="по старой версии", confirmed=True))
        assert stale["isError"] and "stale_version" in stale["content"][0]["text"]
        history = payload(await call(app, "wiki_note_history", note_id=added["note_id"]))
        assert [(v["version"], v["text"], v["reason"]) for v in history["versions"]] == [
            (1, SECRET_TEXT, None), (2, SECRET_TEXT + " (уточнено)", "уточнил человек")]
        assert [j["action"] for j in history["journal"]] == ["note_add", "note_edit"]

        gone = payload(await call(app, "wiki_note_retract", note_id=added["note_id"], expected_version=2,
                                  reason="человек отозвал", confirmed=True))
        assert gone["retracted"] and gone["version"] == 3
        assert payload(await call(app, "wiki_topic", key=entity_key(person)))["sections"][0]["notes"] == []
        assert payload(await call(app, "wiki_search", query="личная запись"))["notes"] == []


async def test_other_roles_get_neither_reading_search_nor_writing(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        person = await add_owner_person(monkeypatch)
        await seed("dot", "other")
        section = await open_section(app, person)
        note = payload(await call(app, "wiki_note_add", section_id=section["section_id"], kind="fact",
                                  text=SECRET_TEXT, confirmed=True, source_label="синтетика"))
        attempts = (
            ("wiki_topics", {}), ("wiki_topic", {"key": entity_key(person)}), ("wiki_search", {"query": "запись"}),
            ("wiki_note_history", {"note_id": note["note_id"]}),
            ("wiki_section_create", {"topic_key": entity_key(person), "title": "Чужой", "personal": False,
                                     "confirmed": True}),
            ("wiki_note_add", {"section_id": section["section_id"], "kind": "note", "text": "Чужая",
                               "confirmed": True, "source_label": "x"}),
            ("wiki_note_edit", {"note_id": note["note_id"], "expected_version": 1, "text": "Чужая", "confirmed": True}),
            ("wiki_note_retract", {"note_id": note["note_id"], "expected_version": 1, "reason": "x", "confirmed": True}),
        )
        for name, args in attempts:
            reply = await call(app, name, agent="other", **args)
            assert refused(reply), name
            assert SECRET_TEXT not in reply.text, name
        # an agent the hub does not know, and calls that name no agent at all
        for agent in ("codex", None, "hub"):
            assert refused(await call(app, "wiki_topic", agent=agent, key=entity_key(person)))
        assert (await rpc(app, token="x" * 40)).status_code == 401
        assert (await rpc(app, token="r" * 40)).status_code == 401, "a room token is not the hub's"
        page = payload(await call(app, "wiki_topic", key=entity_key(person)))
        assert [n["version"] for n in page["sections"][0]["notes"]] == [1]  # nothing was changed


async def test_the_switch_and_the_rights_are_read_on_every_call(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        person = await add_owner_person(monkeypatch)
        await seed("dot")
        await open_section(app, person)
        async with get_session() as db:
            await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(allow=["aib"]))
        assert (await call(app, "wiki_topics")).status_code == 403
        async with get_session() as db:
            await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(allow=["vera/wiki"]))
            await db.execute(update(HubUpstreamRow).values(enabled=False))
        assert (await call(app, "wiki_topics")).status_code == 403
        async with get_session() as db:
            await db.execute(update(HubUpstreamRow).values(enabled=True))
        assert payload(await call(app, "wiki_topics"))["found"] == 1


async def test_a_note_source_is_an_event_the_reader_may_see(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        person = await add_owner_person(monkeypatch)
        event = await add_event("synthetic-source")
        await seed("dot")
        section = await open_section(app, person)
        unconfirmed = {"section_id": section["section_id"], "kind": "fact", "text": SECRET_TEXT}
        assert result(await call(app, "wiki_note_add", **unconfirmed, source_event_id=event))["isError"]
        refused_write = await call(app, "wiki_note_add", **unconfirmed, confirmed=False, source_event_id=event)
        assert result(refused_write)["isError"]
        assert payload(await call(app, "wiki_topic", key=entity_key(person)))["sections"][0]["notes"] == []
        body = {**unconfirmed, "confirmed": True}
        both = await call(app, "wiki_note_add", **body, source_event_id=event, source_label="тоже метка")
        assert result(both)["isError"] and "invalid" in result(both)["content"][0]["text"]
        neither = await call(app, "wiki_note_add", **body)
        assert result(neither)["isError"]
        missing = await call(app, "wiki_note_add", **body, source_event_id=event + 50)
        assert result(missing)["isError"] and "not_found" in result(missing)["content"][0]["text"]
        added = payload(await call(app, "wiki_note_add", **body, source_event_id=event))
        assert added["source"]["event_id"] == event and added["source"]["source"] == "vera_chat"
        async with get_session() as db:
            await db.execute(update(EventRow).where(EventRow.id == event).values(triage_status="hidden"))
        page = payload(await call(app, "wiki_topic", key=entity_key(person)))
        assert page["sections"][0]["notes"] == [] and page["sections"][0]["closed_sources"] == 1
        assert payload(await call(app, "wiki_search", query="личная запись"))["notes"] == []


async def test_the_audit_names_the_agent_and_the_tool_never_the_text(monkeypatch, sqlite_db):
    async with wiki_app(monkeypatch) as app:
        person = await add_owner_person(monkeypatch)
        await seed("dot")
        section = await open_section(app, person)
        await call(app, "wiki_note_add", section_id=section["section_id"], kind="note", text=SECRET_TEXT,
                   confirmed=True, source_label="синтетика")
        async with get_session() as db:
            rows = (await db.scalars(select(McpAuditRow).where(McpAuditRow.target_kind == hub.AUDIT_KIND))).all()
        assert [r.tool for r in rows] == ["wiki_section_create", "wiki_note_add"]
        assert all(r.client == "hub/dot" and r.args == {"hub": "dot"} for r in rows)
        assert SECRET_TEXT not in repr([(r.tool, r.args) for r in rows])
