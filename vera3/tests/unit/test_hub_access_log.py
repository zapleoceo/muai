"""История доступа: кто, кому и что открыл или закрыл, без токенов и без пустых записей."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from sqlalchemy import select
from test_hub_access import PATH, put, read, seed, stored
from vera_hub import cli
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.hub import access_log
from vera_shared.hub.repo_agents import create_agent, update_agent
from vera_shared.journal.undo import UndoRefused, undo_entry
from vera_shared.pult_bridge import ACTOR

pytestmark = pytest.mark.asyncio
LOG = PATH + "/log"
AGENT = "/console/api/vera/hub/agent"


async def entries(api) -> list[dict]:
    reply = await api.get(LOG)
    assert reply.status_code == 200 and reply.headers["cache-control"].startswith("no-store")
    assert "private" not in reply.text
    return reply.json()["entries"]


def moved(entry: dict) -> dict[str, tuple[str, str]]:
    return {row["id"]: (row["was"], row["level"]) for row in entry["changes"]}


async def test_only_the_owner_reads_the_history(sqlite_db):
    async with client(console_app(), signed_in=False) as api:
        assert (await api.get(LOG)).status_code == 401


async def test_grant_and_revoke_are_written_newest_first(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        assert await entries(api) == []
        await put(api, "aib/broker", "write")
        await put(api, "aib/broker", "read")
        await put(api, "aib/broker", "none")
        rows = await entries(api)
    assert [moved(row) for row in rows] == [{"aib/broker": ("read", "none")}, {"aib/broker": ("write", "read")},
                                            {"aib/broker": ("none", "write")}]
    assert {(row["by"], row["action"], row["subject"], row["future"]) for row in rows} == {
        ("owner", "access", "probe", None)}
    assert all(row["at"] for row in rows)


async def test_a_revoke_from_the_star_is_one_closed_connector(sqlite_db):
    await seed(sqlite_db, ["*"])
    async with client(console_app()) as api:
        await put(api, "aib/broker", "none")
        [row] = await entries(api)
    assert moved(row) == {"aib/broker": ("read", "none")} and row["future"] is False


async def test_later_changes_of_the_connector_list_do_not_rewrite_history(sqlite_db):
    await seed(sqlite_db, ["*"])
    async with client(console_app()) as api:
        await put(api, "aib/broker", "none")
        await put(api, "aib/broker", "read")
        said = await entries(api)
        async with sqlite_db() as db:
            db.add(HubUpstreamRow(id=9, project="aib", slug="fresh", title="Fresh", url="https://private.example"))
            await db.delete(await db.get(HubUpstreamRow, 1))
            await db.commit()
        assert await entries(api) == said
    assert [[(c["id"], c["title"], c["level"]) for c in row["changes"]] for row in said] == [
        [("aib/broker", "Broker", "read")], [("aib/broker", "Broker", "none")]]


async def test_rights_are_not_saved_when_the_history_fails(sqlite_db, monkeypatch):
    await seed(sqlite_db, ["vera"])

    async def broken(*args, **kwargs):
        raise RuntimeError("journal is down")

    async with client(console_app()) as api:
        rev = (await read(api))["rev"]
        monkeypatch.setattr(access_log.audit, "record", broken)
        with pytest.raises(RuntimeError):
            await put(api, "aib/broker", "read", rev)
    with pytest.raises(RuntimeError):
        await update_agent(1, add=["aib/broker"])
    assert await stored(sqlite_db) == ["vera"]


async def test_the_same_rights_sent_again_leave_no_trace(sqlite_db):
    await seed(sqlite_db, ["aib/broker", "vera"])
    await update_agent(1, ["vera", "aib/broker"])
    await update_agent(1, add=["vera"])
    assert await access_log.recent(10) == []


async def test_a_refused_or_empty_change_leaves_no_trace(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        rev = (await read(api))["rev"]
        assert (await put(api, "vera/memory", "read")).status_code == 200
        assert (await put(api, "aib/broker", "read", rev + 1)).status_code == 409
        assert (await api.post(AGENT, json={"id": 1, "enabled": True, "note": "new"})).status_code == 200
        assert await entries(api) == []


async def test_an_agent_calling_the_console_is_named(sqlite_db):
    await seed(sqlite_db, ["vera"])
    token = ACTOR.set("hub/duet")
    try:
        await update_agent(1, add=["aib/broker"])
    finally:
        ACTOR.reset(token)
    async with client(console_app()) as api:
        [row] = await entries(api)
    assert row["by"] == "hub/duet" and moved(row) == {"aib/broker": ("none", "read")}


async def test_client_events_never_carry_the_token(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        made = (await api.post(AGENT, json={"name": "duet", "allow": ["aib/video"]})).json()["token"]
        await api.post(AGENT, json={"id": 1, "enabled": False})
        await api.post(AGENT, json={"id": 1, "enabled": True})
        fresh = (await api.post(AGENT + "/rotate", json={"id": 1})).json()["token"]
        rows = await entries(api)
    assert [(row["action"], row["subject"]) for row in rows] == [
        ("token", "probe"), ("enabled", "probe"), ("disabled", "probe"), ("created", "duet")]
    assert moved(rows[-1]) == {"aib/video": ("none", "read")}
    async with sqlite_db() as db:
        kept = "".join(repr(vars(row)) for row in await db.scalars(select(McpAuditRow)))
    assert made not in kept and fresh not in kept and made[:9] not in kept and fresh[:9] not in kept


async def test_the_old_form_and_the_command_line_are_written_too(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        assert (await api.post(AGENT, json={"id": 1, "allow": ["aib/broker"]})).status_code == 200
        assert "updated" in await cli.set_agent("probe", None, None, ["vera"])
        rows = await entries(api)
    assert await stored(sqlite_db) == ["aib/broker", "vera"]
    assert [row["by"] for row in rows] == ["cli", "owner"]
    assert moved(rows[0]) == {"vera/memory": ("none", "read")}


async def test_other_journal_rows_stay_out_and_undo_refuses(sqlite_db):
    await create_agent("probe", ["vera"])
    async with sqlite_db() as db:
        db.add(McpAuditRow(client="duet", tool="hide_event", args={}, target_kind="event", target_id=5))
    [row] = await access_log.recent(10)
    async with sqlite_db() as db:
        with pytest.raises(UndoRefused):
            await undo_entry(db, row.id, "duet", True)
        assert (await db.scalar(select(HubAgentRow))).allow == ["vera"]
