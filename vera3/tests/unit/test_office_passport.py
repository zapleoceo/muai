"""Strict acquisition is opt-in and does not break enrollment or ordinary reads."""
import json

import pytest
from test_mcp_room_auth import _auth, _open_client, _rpc
from vera_shared.db.models_room import RoomTaskRow


@pytest.mark.asyncio
async def test_current_bound_passport_only_acquires_a_lease(monkeypatch, sqlite_db):
    token = "passport-fixture-token-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setenv("ROOM_TOKENS", "dot:" + token)
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", "dot")
    monkeypatch.setenv("OFFICE_PASSPORT_REQUIRED_ACTORS", "dot")

    async with _open_client() as client:
        async def tool(name, **kwargs):
            req = _rpc("tools/call", {"name": name, "arguments": kwargs})
            reply = (await client.post("/mcp", json=req, headers=_auth(token))).json()["result"]
            return {} if reply.get("isError") else reply["structuredContent"]

        direct = "room_task_claim"
        assert not (await tool(direct, task_id="before")).get("ok")
        assert not (await tool("room_task_next")).get("ok")
        assert not (await tool("room_task_handoff_accept", task_id="before")).get("ok")
        assert not (await tool("office_accept", instance="fake", offer_id="fake", offer_epoch=1)).get("ok")

        official = await tool("room_executor_register", model="fixture-1", label="Acer_Inbox")
        sibling = await tool("room_executor_register", model="fixture-2", label="Acer_Inbox")
        monkeypatch.setenv("OFFICE_PASSPORT_BINDINGS", json.dumps({"dot": {official["instance_id"]: "Acer_Inbox"}}))
        handle, rules = official["instance"], official["rules"]

        async def ack(instance):
            return await tool("room_rules_ack", instance=instance,
                              version=rules["version"], sha256=rules["sha256"])

        async def hello(instance, **override):
            fields = {"instance": instance, "machine": "fixture-ac", "runtime": "fixture", "account": "dot",
                      "registration_version": 2, **override}
            return await tool("office_hello", **fields)

        async def probe(instance):
            check = (await tool("office_wait", instance=instance))["probes"][0]
            return await tool("office_probe_result", instance=instance, probe_id=check["probe_id"],
                              answer=check["challenge"])

        assert (await hello(handle))["ok"]
        assert not (await tool(direct, task_id="no-ack", instance=handle)).get("ok")
        assert (await ack(handle))["ok"]
        assert not (await tool(direct, task_id="no-probe", instance=handle)).get("ok")
        assert (await probe(handle))["passed"]
        assert not (await tool(direct, task_id="owner-spoof", instance=handle, account="other")).get("ok")
        assert not (await tool(direct, task_id="role-spoof", instance=handle, session="NotAcer")).get("ok")
        assert (await ack(sibling["instance"]))["ok"]
        assert (await hello(sibling["instance"]))["ok"]
        assert (await probe(sibling["instance"]))["passed"]
        assert not (await tool(direct, task_id="shared-spoof", instance=sibling["instance"])).get("ok")
        claimed = (await tool(direct, task_id="valid", instance=handle))["task"]
        assert claimed["holder_session"] == "Acer_Inbox" and claimed["holder_account"] == "dot"

        resumed = await tool("room_executor_register", model="fixture-1", label="Acer_Inbox", resume=handle)
        assert resumed["epoch"] > official["epoch"]
        assert not (await tool(direct, task_id="old-epoch", instance=handle)).get("ok")
        assert (await ack(resumed["instance"]))["ok"]
        assert not (await tool(direct, task_id="not-reconnected", instance=resumed["instance"])).get("ok")
        assert (await hello(resumed["instance"]))["ok"]
        assert not (await tool(direct, task_id="not-reprobed", instance=resumed["instance"])).get("ok")
        assert (await probe(resumed["instance"]))["passed"]
        assert (await tool(direct, task_id="new-epoch", instance=resumed["instance"]))["ok"]
        assert (await hello(resumed["instance"], runtime=" "))["ok"]
        assert not (await tool(direct, task_id="empty-runtime", instance=resumed["instance"])).get("ok")
        assert (await hello(resumed["instance"]))["ok"]

        async with sqlite_db() as db:
            db.add(RoomTaskRow(room="main", task_id="queued-fixture", title="Queued fixture",
                               project="vera", responsible="Acer_Inbox", next_action="Read",
                               created_by="sender", status="open", auto_pickup=True))
            await db.commit()
        grabbed = await tool("room_task_next", instance=resumed["instance"])
        assert grabbed["task"]["task_id"] == "queued-fixture"
        assert grabbed["task"]["holder_session"] == "Acer_Inbox"


@pytest.mark.asyncio
async def test_shared_principal_cannot_take_another_sessions_offer_or_lease(monkeypatch, sqlite_db):
    from office_e4_synthetic import SyntheticAccess, offered, open_task, set_policy
    from vera_mcp import office_rules
    from vera_mcp.office_passport import admission
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.office.registry import enrollment, probing
    from vera_shared.room import handoff, tasks
    from vera_shared.room.lease_instances import instance_profile, register_instance
    from vera_shared.room.task_errors import TaskBusy

    principal = "claude"
    monkeypatch.setenv("OFFICE_PASSPORT_REQUIRED_ACTORS", principal)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")

    async def ready(label, resume=None):
        reg = await register_instance(principal=principal, label=label, resume=resume,
                                      client_info={"executor_model": "fixture-1"})
        handle = reg["instance"]
        await instance_profile(principal, handle, acknowledgement=(office_rules.VERSION, office_rules.DIGEST))
        await enrollment.office_hello(principal, handle, enrollment.HelloClaim(
            "fixture", "fixture-machine", principal, ("Office",), registration_version=2))
        challenge = (await probing.office_wait(principal, handle))["probes"][0]
        await probing.office_probe_result(principal, handle, challenge["probe_id"], challenge["challenge"])
        return reg

    one = await ready("Fixture_A")
    two = await ready("Fixture_B")
    two = await ready("Fixture_B", two["instance"])
    monkeypatch.setenv("OFFICE_PASSPORT_BINDINGS", json.dumps({principal: {
        one["instance_id"]: "Fixture_A", two["instance_id"]: "Fixture_B",
    }}))
    gate = admission(principal)
    await tasks.claim(room="main", task_id="session-lease", agent=principal, lease_seconds=900,
                      instance=one["instance"], lease_gate=gate)
    with pytest.raises(TaskBusy, match="different executor session"):
        await tasks.claim(room="main", task_id="session-lease", agent=principal, lease_seconds=900,
                          instance=two["instance"], takeover=True, lease_gate=gate)

    sender = await tasks.claim(room="main", task_id="session-handoff", agent="sender", lease_seconds=900)
    hand = await handoff.offer(room="main", task_id="session-handoff", agent="sender",
                               fencing_token=sender["fencing_token"], to_agent=principal, to_session="Fixture_A")
    with pytest.raises(handoff.HandoffError, match="not addressed"):
        await handoff.accept(room="main", task_id="session-handoff", agent=principal,
                             offer_id=hand["offer_id"], instance=two["instance"], lease_gate=gate)
    done = await handoff.accept(room="main", task_id="session-handoff", agent=principal,
                                offer_id=hand["offer_id"], instance=one["instance"], lease_gate=gate)
    assert done["holder_session"] == "Fixture_A"

    await set_policy(sqlite_db, [principal])
    await open_task(sqlite_db, "session-offer")
    offer = await offered(sqlite_db, "session-offer")
    pair = {one["instance_id"]: one, two["instance_id"]: two}
    target = pair[offer.executor_id]
    other = next(item for item in pair.values() if item != target)
    with pytest.raises(OfferLost):
        await office_accept(principal, other["instance"], offer.offer_id, offer.offer_epoch,
                            access=SyntheticAccess(), lease_gate=gate)
    accepted = await office_accept(principal, target["instance"], offer.offer_id, offer.offer_epoch,
                                   access=SyntheticAccess(), lease_gate=gate)
    assert accepted.instance_id == target["instance_id"]
    with pytest.raises(OfferLost):
        await office_accept(principal, other["instance"], offer.offer_id, offer.offer_epoch,
                            access=SyntheticAccess(), lease_gate=gate)
