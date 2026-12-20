"""One verified Room epoch can check exactly one checkout without readiness or delivery."""
import json
import secrets

import pytest
from test_mcp_room_auth import _auth, _open_client, _rpc, _tool_names
from vera_mcp.office_probe_binding import ENV, configured
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    register_workspace,
    revoke_workspace,
)
from vera_shared.office.routing.grants_service import set_project_grants

MACHINE = "ACERDZ"
SESSION = "Acer_Vera"
PATH = "D:/Projects/Vera-office"
REPO = "zapleoceo/muai"


async def _call(client, token, method, *, denied=False, **params):
    req = _rpc("tools/call", {"name": method, "arguments": params})
    result = (await client.post("/mcp", json=req, headers=_auth(token))).json()["result"]
    assert bool(result.get("isError")) == denied, method
    if not denied:
        return result["structuredContent"]
    return None


@pytest.mark.parametrize("raw", ["", "dot", "{}", '{"principal":"dot","session":"Acer_Vera"}'])
def test_partial_binding_does_not_enable_tools(raw, monkeypatch):
    monkeypatch.setenv(ENV, raw)
    assert configured() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["", "claude"])
async def test_only_one_handle_can_probe_and_no_offers(monkeypatch, sqlite_db, other):
    token = secrets.token_urlsafe(36)
    monkeypatch.setenv("ROOM_TOKENS", "dot:" + token)
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", other)
    monkeypatch.setenv("OFFICE_ACCESS_TOOLS", other)
    monkeypatch.delenv(ENV, raising=False)
    async with _open_client() as client:
        issued = await _call(client, token, "room_executor_register", model="fixture-1", session=SESSION)
        rules = issued["rules"]
        ack = await _call(client, token, "room_rules_ack", instance=issued["instance"],
                          version=rules["version"], sha256=rules["sha256"])
        assert ack["ok"]
        impostor = await _call(client, token, "room_executor_register", model="fixture-1", label=SESSION)
    handle = issued["instance"]
    scope = {"principal": "dot", "instance_id": issued["instance_id"], "epoch": issued["epoch"],
                 "session": SESSION, "room": "main", "project": "vera", "repo": REPO,
                 "machine": MACHINE, "workspace_id": "ws-acer", "path": PATH}
    monkeypatch.setenv(ENV, json.dumps(scope))
    await set_project_grants(room="main", project="vera", principals=["dot"], changed_by="fixture", reason="test")
    await register_workspace(WorkspaceGrant("ws-acer", "main", "vera", REPO, "dot", MACHINE, PATH),
                             by="fixture", reason="test")
    async with _open_client() as client:
        names = await _tool_names(client, token)
        assert {"office_hello", "office_access_probe", "office_access_result"} <= names
        if not other:
            assert not {"office_wait", "office_probe_result", "office_accept", "office_decline",
                        "office_report", "office_state"} & names
        else:
            await _call(client, token, "office_accept", instance=handle, offer_id="dummy", offer_epoch=1, denied=True)
            await _call(client, token, "office_wait", instance=handle, denied=True)
        args = {"instance": handle, "machine": MACHINE, "runtime": "codex", "session": SESSION, "account": "dot",
                    "registration_version": 2, "projects_available": ["vera"]}
        for change in ({"machine": "elsewhere"}, {"projects_available": ["vera", "sim"]},
                       {"session": "another"}, {"registration_version": 1}, {"max_parallel": 2},
                       {"instance": impostor["instance"]}, {"instance": issued["instance_id"] + "~wrong"}):
            await _call(client, token, "office_hello", denied=True, **{**args, **change})
        for change in ({"repo": "org/other"}, {"path": PATH + "-other"}, {"session": "other"}, {"epoch": 2}):
            monkeypatch.setenv(ENV, json.dumps({**scope, **change}))
            await _call(client, token, "office_hello", denied=True, **args)
        monkeypatch.setenv(ENV, json.dumps(scope))
        hello = await _call(client, token, "office_hello", **args)
        assert hello["status"] == "enrolling" and hello["account_checked"]
        params = {"instance": handle, "project": "vera", "workspace_id": "ws-acer"}
        for change in ({"room": "other"}, {"project": "sim"}, {"workspace_id": "other"},
                       {"instance": impostor["instance"]}):
            await _call(client, token, "office_access_probe", denied=True, **{**params, **change})
        challenge = await _call(client, token, "office_access_probe", **params)
        reply = {"instance": handle, "nonce": challenge["nonce"], "binding": challenge["binding"],
                     "head": "a" * 40, "remote_head": "b" * 40}
        for change in ({"remote_head": None}, {"instance": impostor["instance"]},
                       {"binding": {**reply["binding"], "repo": "org/other"}}):
            await _call(client, token, "office_access_result", denied=True, **{**reply, **change})
        result = await _call(client, token, "office_access_result", **reply)
        assert result["ok"] and result["project"] == "vera"
        await _call(client, token, "office_access_result", denied=True, **reply)
        async with sqlite_db() as db:
            row = await db.get(OfficeExecutorRow, issued["instance_id"])
            assert row.status == "enrolling" and row.ready_until is None
        if other:
            await revoke_workspace("ws-acer", by="fixture", reason="test")
            await _call(client, token, "office_access_probe", denied=True, **params)
        else:
            new = await _call(client, token, "room_executor_register", resume=handle, model="fixture-1")
            await _call(client, token, "office_access_probe", denied=True, **params)
            await _call(client, token, "office_hello", denied=True, **{**args, "instance": new["instance"]})


def test_ambiguous_principal_cannot_start_in_probe_only_mode(monkeypatch):
    from vera_mcp.server import build_room_mcp

    monkeypatch.setenv(ENV, json.dumps({"principal": "dot", "instance_id": "li_0000000000000001", "epoch": 1,
                       "session": SESSION, "room": "main", "project": "vera", "machine": MACHINE, "repo": REPO,
                       "workspace_id": "ws-acer", "path": PATH}))
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", "claude,dot")
    with pytest.raises(ValueError, match="probe-only"):
        build_room_mcp()
