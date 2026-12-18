"""A rules digest change requires a deliberate ACK on the still-valid instance."""
from hashlib import sha256

import pytest
from test_mcp_room_auth import _auth, _open_client, _rpc
from vera_mcp import office_rules
from vera_shared.room.lease_instances import instance_profile

V2_DIGEST = "9a72d47c51f19286d671f6205674433ef9f55fb6e97ff749c2a70cd6e2aaa0a4"


def test_v3_only_adds_the_reserve_rule():
    rules = office_rules.snapshot()
    assert rules["version"] == 3
    old, extra = rules["text"].split("\n7. ", 1)
    previous_text = old.replace("Версия 3.", "Версия 2.", 1) + "\n"
    assert sha256(previous_text.encode()).hexdigest() == V2_DIGEST
    assert sha256(rules["text"].encode()).hexdigest() == rules["sha256"]
    assert "DOT и Claude Duet" in extra and "невзятые входящие, затем" in extra


@pytest.mark.asyncio
async def test_v2_ack_requires_read_and_reack_before_claim_or_offer(monkeypatch, sqlite_db):
    token = "rules-v3-fixture-token-abcdefghijklmnopqrstuvwxyz"
    monkeypatch.setenv("ROOM_TOKENS", "dot:" + token)
    monkeypatch.setenv("OFFICE_EXECUTOR_TOOLS", "dot")
    async with _open_client() as client:
        async def tool(name, **kwargs):
            req = _rpc("tools/call", {"name": name, "arguments": kwargs})
            reply = await client.post("/mcp", json=req, headers=_auth(token))
            return reply.json()["result"]

        reg = (await tool("room_executor_register", model="codex-fixture-3"))["structuredContent"]
        handle, version, digest = reg["instance"], reg["rules"]["version"], reg["rules"]["sha256"]
        await instance_profile("dot", handle, acknowledgement=(2, V2_DIGEST))
        for name, params in [
            ("room_task_claim", {"task_id": "rules-test"}),
            ("room_task_next", {}),
            ("room_task_handoff_accept", {"task_id": "rules-test"}),
            ("office_accept", {"offer_id": "not-an-offer", "offer_epoch": 1}),
        ]:
            refused = (await tool(name, instance=handle, **params))["structuredContent"]
            assert not refused["ok"] and refused["required"] == "room_rules_ack"
            assert refused["rules"]["sha256"] == digest
        for wrong_version, wrong_digest in [(2, V2_DIGEST), (version, V2_DIGEST)]:
            result = await tool("room_rules_ack", instance=handle, version=wrong_version, sha256=wrong_digest)
            assert result["structuredContent"]["rules_outdated"]
        assert (await instance_profile("dot", handle))["rules_version"] == 2
        ack = await tool("room_rules_ack", instance=handle, version=version, sha256=digest)
        assert ack["structuredContent"]["ok"]
        profile = await instance_profile("dot", handle)
        assert profile["rules_version"] == 3 and profile["rules_epoch"] == reg["epoch"]
        claim = await tool("room_task_claim", task_id="rules-test", instance=handle)
        assert claim["structuredContent"]["ok"]
        # Without a real offer the request now reaches E4 and fails there, not at onboarding.
        denied = await tool("office_accept", instance=handle, offer_id="not-an-offer", offer_epoch=1)
        assert denied.get("isError")
