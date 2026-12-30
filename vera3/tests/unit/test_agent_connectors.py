"""Per-subject grants do not mutate the Hub client's access or disclose transport data."""
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import sniffer
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub import access_log
from vera_shared.hub.agent_access import allowed_connectors, connector_allowed
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import agent_draft_from
from vera_shared.office.ports.model_gateway import ModelInfo

pytestmark = pytest.mark.asyncio
PATH = "/console/api/agents/connectors"
TOOL = "tool:vera:dispatcher"
ROLE = "role:vera:secretary"
TARGET = "personal/calendar"


async def setup(sqlite_db, monkeypatch):
    async with sqlite_db() as db:
        db.add(HubAgentRow(name="legacy", token_hash="private_hash", token_prefix="private", allow=["vera"]))
        for ident, project, slug in [(1, "personal", "calendar"), (2, "stepan", "stepan"),
                                     (3, "vera", "notes"), (4, "sim", "hidden")]:
            db.add(HubUpstreamRow(id=ident, project=project, slug=slug, url="https://private.example",
                                  secret_enc="private", health_error="private", summary="private",
                                  enabled=ident != 3, access_generation=7))
    remote = AsyncMock(return_value={"items": [{"id": "scanner", "name": "Scanner", "version": 1,
                                               "queue": None, "workflow": "search", "prompt": "private"}]})
    monkeypatch.setattr(sniffer, "_call", remote)
    return remote


async def read(api):
    response = await api.get(PATH)
    assert response.status_code == 200 and "private" not in response.text
    assert response.headers["cache-control"].startswith("no-store")
    return {r["id"]: r for r in response.json()["subjects"]}


def change(row, grant=True, target=TARGET):
    return {"subject_id": row["id"], "connector_id": target, "grant": grant, "expected_rev": row["rev"]}


async def test_console_only_exact_assignments(sqlite_db, monkeypatch):
    remote = await setup(sqlite_db, monkeypatch)
    app = console_app()
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json={})).status_code == 401
    async with client(app) as api:
        snapshot = (await api.get(PATH)).json()
        rows = await read(api)
        assert not rows[TOOL]["allow"] and 0 <= rows[TOOL]["rev"] < 2**53
        connectors = {r["id"]: r for r in snapshot["connectors"]}
        assert {k for k in connectors if "/" in k} == {TARGET, "vera/notes"}
        assert len([c for c in connectors.values() if c["state"] == "needs_setup"]) == 6
        data = change(rows[TOOL])
        assert (await api.post(PATH, json=data, headers={"Origin": "https://elsewhere.example"})).status_code == 403
        for bad in ("*", "personal", "unknown/unknown", "stepan/stepan", "sim/hidden"):
            assert (await api.post(PATH, json=change(rows[TOOL], target=bad))).status_code == 404
        for bad in ("source:gmail", "vera/notes"):
            assert (await api.post(PATH, json=change(rows[TOOL], target=bad))).status_code == 409
        assert (await api.post(PATH, json={**data, "grant": 1})).status_code == 422
        assert (await api.post(PATH, json={**data, "subject_id": "tool:vera:unknown"})).status_code == 404
        assert not await allowed_connectors(TOOL)
        assert (await api.post(PATH, json=data)).status_code == 200
        assert (await api.post(PATH, json=data)).status_code == 409
        assert await connector_allowed(TOOL, TARGET)
        assert not await allowed_connectors(ROLE)
        assert not await allowed_connectors("tool:sniffer:scanner")
        remote.side_effect = TimeoutError
        assert (await api.get(PATH)).json()["unavailable"] == ["sniffer"]
        assert (await api.post(PATH, json=change((await read(api))[TOOL], False))).status_code == 200
        assert not await connector_allowed(TOOL, TARGET)
    async with sqlite_db() as db:
        legacy = await db.get(HubAgentRow, 1)
        assert legacy.allow == ["vera"] and legacy.token_hash == "private_hash"


async def test_role_inheritance_revoke_and_new_generation(sqlite_db, monkeypatch):
    await setup(sqlite_db, monkeypatch)
    async with client(console_app()) as api:
        rows = await read(api)
        assert (await api.post(PATH, json=change(rows[ROLE]))).status_code == 200
        assert await allowed_connectors(TOOL) == [TARGET]
        assert (await api.post(PATH, json=change(rows[TOOL], False))).status_code == 409
        tool = (await read(api))[TOOL]
        assert tool["inherited"] == [TARGET] and not tool["direct"]
        assert (await api.post(PATH, json=change(tool, False))).json()["subject"]["allow"] == []
        assert not await allowed_connectors(TOOL)
        assert await allowed_connectors("tool:vera:draft") == [TARGET]
        assert (await api.post(PATH, json=change((await read(api))[TOOL]))).status_code == 200
        assert await allowed_connectors(TOOL) == [TARGET]
        stale = (await read(api))[TOOL]
        async with sqlite_db() as db:
            server = await db.get(HubUpstreamRow, 1)
            server.enabled = False
        assert not await allowed_connectors(TOOL)
        async with sqlite_db() as db:
            server = await db.get(HubUpstreamRow, 1)
            server.enabled = True
            server.access_generation += 1
        assert not await allowed_connectors(TOOL)
        assert not await allowed_connectors(ROLE)
        assert (await api.post(PATH, json=change(stale))).status_code == 409


async def test_every_switch_is_written_to_the_history(sqlite_db, monkeypatch):
    await setup(sqlite_db, monkeypatch)
    async with client(console_app()) as api:
        assert (await api.post(PATH, json=change((await read(api))[TOOL]))).status_code == 200
        assert (await api.post(PATH, json=change((await read(api))[TOOL], False))).status_code == 200
    rows = await access_log.recent(10)
    assert [(row.client, row.args["subject"]) for row in rows] == [("owner", TOOL)] * 2
    assert [[(c["id"], c["was"], c["level"]) for c in row.after["changes"]] for row in rows] == [
        [(TARGET, "read", "none")], [(TARGET, "none", "read")]]


async def test_profiles_and_sniffer_are_independent(sqlite_db, monkeypatch):
    await setup(sqlite_db, monkeypatch)
    draft = agent_draft_from("dispatcher", {"app": "vera", "model": "codex-sub/test", "name": "Tester",
                                            "persona": "Initial", "active": True})
    await builder.save_agent_def(draft, expected_version=0, changed_by="tester",
                                 catalog=(ModelInfo("codex-sub/test", True, ("interactive",)),))
    async with client(console_app()) as api:
        rows = await read(api)
        for key in ("persona:dispatcher", "tool:sniffer:sniffer", "tool:sniffer:scanner"):
            assert (await api.post(PATH, json=change(rows[key]))).status_code == 200
            assert await allowed_connectors(key) == [TARGET]
            assert not await allowed_connectors(TOOL)
            assert (await api.post(PATH, json=change((await read(api))[key], False))).status_code == 200
            assert not await allowed_connectors(key)

async def test_no_delegation_to_personal_gateways_and_offline_revoke(sqlite_db, monkeypatch):
    remote = await setup(sqlite_db, monkeypatch)
    async with sqlite_db() as db:
        db.add(HubUpstreamRow(id=5, project="personal", slug="alias",
                              url="https://private.example/mcp/google-hub", enabled=True))
    async with client(console_app()) as api:
        rows = await read(api)
        source = next(r for r in (await api.get(PATH)).json()["connectors"] if r["id"] == "personal/alias")
        assert source["state"] == "needs_setup" and "DOT" in source["reason"]
        assert (await api.post(PATH, json=change(rows[ROLE], target=source["id"]))).status_code == 409
        key = "tool:sniffer:scanner"
        assert (await api.post(PATH, json=change(rows[key]))).status_code == 200
        remote.side_effect = TimeoutError
        snapshot = await read(api)
        assert snapshot[key]["allow"] == [TARGET]
        remote.reset_mock()
        assert (await api.post(PATH, json=change(snapshot[key], False))).status_code == 200
        remote.assert_not_awaited()
        assert not await allowed_connectors(key)


async def test_catalogue_groups_calls_and_hides_inactive_profiles(sqlite_db, monkeypatch):
    from vera_shared.llm.agent_registry import CATALOG
    from vera_shared.llm.employee_roles import ROLES, role_for_tool

    await setup(sqlite_db, monkeypatch)
    draft = agent_draft_from("inactive", {"app": "vera", "model": "codex-sub/test",
                                          "name": "Inactive", "persona": "Initial", "active": False})
    await builder.save_agent_def(draft, expected_version=0, changed_by="tester", catalog=None)
    async with client(console_app()) as api:
        rows = await read(api)
        assert "persona:inactive" not in rows
        assert {k for k in rows if k.startswith("role:")} == {"role:vera:" + k for k in ROLES} - {"role:vera:otk"}
        calls = {k.removeprefix("tool:vera:"): r for k, r in rows.items() if k.startswith("tool:vera:")}
        assert set(calls) == set(CATALOG) - {"otk"}  # проверка кода отключена: роль и её инструмент не показаны
        assert {k for k, r in calls.items() if r["connector_reader"]} == {
            "search", "agent-loop", "draft", "translate"}
        for key, row in calls.items():
            assert row["parent"] == "role:vera:" + role_for_tool(key)
        assert (await api.post(PATH, json={"subject_id": "persona:inactive", "connector_id": TARGET,
                                          "grant": True, "expected_rev": 0})).status_code == 404
