from urllib.parse import parse_qs, urlparse

import pytest
from test_mcp_room_auth import _auth, _rpc
from test_room_oauth import (
    RESOURCE,
    SCOPES,
    AnyUrl,
    AuthorizationParams,
    OAuthClientInformationFull,
    RoomOAuthProvider,
    _client,
)
from vera_mcp.office_rules import snapshot


@pytest.mark.asyncio
async def test_oauth_enrollment_and_independent_acknowledgements(
    monkeypatch, sqlite_db
):
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("ROOM_OAUTH_ACTORS", "claude-duet,claude-cloud")
    monkeypatch.setenv("ROOM_OAUTH_KEY", "local-fixture-not-production-" + "x" * 32)
    monkeypatch.setenv("INTERNAL_SECRET", "fixture-only")
    monkeypatch.setenv("ROOM_TOKENS", "other:" + "x" * 40)
    monkeypatch.setenv("ROOM_OAUTH_REDIRECT_HOSTS", "claude.ai,chatgpt.com")
    provider = RoomOAuthProvider()
    tokens = {}
    async with _client() as c:
        for actor in ["claude-duet", "claude-cloud"]:
            url = AnyUrl("https://claude.ai/api/mcp/auth_callback")
            client = OAuthClientInformationFull(
                client_id="test-" + actor,
                token_endpoint_auth_method="none",
                redirect_uris=[url],
                client_name="fixture",
            )
            await provider.register_client(client)
            params = AuthorizationParams(
                state="s1",
                scopes=SCOPES,
                code_challenge="x" * 43,
                redirect_uri=url,
                redirect_uri_provided_explicitly=True,
                resource=RESOURCE,
            )
            consent = await provider.authorize(client, params)
            ticket = parse_qs(urlparse(consent).query)["ticket"][0]
            r = await c.post(
                "/oauth/internal/consent",
                json={"ticket": ticket, "actor": actor},
                headers={"X-Internal-Secret": "fixture-only"},
            )
            assert r.status_code == 200
            code = parse_qs(urlparse(r.json()["redirect_uri"]).query)["code"][0]
            loaded = await provider.load_authorization_code(client, code)
            assert loaded.subject == actor
            tokens[actor] = (
                await provider.exchange_authorization_code(client, loaded)
            ).access_token

        async def tool(actor, name, **kwargs):
            resp = await c.post(
                "/mcp",
                json=_rpc("tools/call", {"name": name, "arguments": kwargs}),
                headers=_auth(tokens[actor]),
            )
            assert resp.status_code == 200
            result = resp.json()["result"]
            if result.get("isError"):
                assert "stale_instance" in result["content"][0]["text"]
                return {"ok": False, "stale": True}
            return result["structuredContent"]

        a, b = tokens
        for actor in tokens:
            data = await tool(actor, "room_inbox", consumer="shared")
            assert data["agent"] == actor
            assert data["rules"] == snapshot()
        assert data["required"] == "room_executor_register"
        # Registration stays mandatory before admission (owner's rule).
        refused = await tool(b, "room_task_claim", task_id="fixture-unregistered")
        assert not refused["ok"] and refused["required"] == "room_executor_register"
        assert not (await tool(b, "room_task_next"))["ok"]
        one = await tool(b, "room_executor_register", model="fixture-1")
        two = await tool(b, "room_executor_register", model="fixture-2")
        assert one["instance_id"] != two["instance_id"]
        handle = one["instance"]
        assert one["passport_request"]["tool"] == "room_executor_report"
        response = await tool(b, "room_executor_report", instance=handle,
                              model={"declared": "fixture-1"}, hardware={"name": "Acer"})
        assert response["ok"] and response["executor_id"] == one["instance_id"]
        assert "passport_request" not in await tool(b, "room_inbox", instance=handle)
        rule = snapshot()
        ack = {"version": rule["version"], "sha256": rule["sha256"], "instance": handle}
        assert not (await tool(b, "room_rules_ack", **{**ack, "version": -1}))["ok"]
        assert (await tool(a, "room_rules_ack", **ack))["stale"]
        for method in ("room_tasks", "room_task_inventory", "room_task_changes", "room_history"):
            for params, required in [({}, "room_executor_register"), ({"instance": handle}, "room_rules_ack")]:
                blocked = await tool(b, method, **params)
                assert blocked["required"] == required and blocked["ok"] is False
                assert not {"messages", "tasks", "my_tasks", "events"}.intersection(blocked)
        sender = (await tool(a, "room_executor_register", model="fixture-3", session="trial"))["instance"]
        assert (await tool(a, "room_rules_ack", **{**ack, "instance": sender}))["ok"]
        early = await tool(b, "room_task_claim", task_id="fixture-unregistered", instance=handle)
        assert not early["ok"] and early["required"] == "room_rules_ack"
        assert (await tool(b, "room_rules_ack", **ack))["ok"]
        for method, params in [("room_task_claim", {"task_id": "fixture-unregistered"}), ("room_task_next", {})]:
            needs = await tool(a, method, instance=sender, **params)
            assert not needs["ok"] and needs["required"] == "room_executor_report"
        for actor, own in [(a, sender), (b, handle)]:
            reported = await tool(actor, "room_executor_report", instance=own, work=[])
            assert reported["passport_receipt"]["recorded"] and reported["next_step"] == "room_task_next"
        assert (await tool(b, "room_task_claim", task_id="fixture-unregistered", instance=handle))["ok"]
        report = await tool(b, "room_executor_report", instance=handle, work=[{"task_id": "stale"}])
        check = report["pm_briefing"]["work_check"]
        assert check["missing_from_report"] == ["fixture-unregistered"]
        assert check["without_current_lease"] == ["stale"]
        assert report["next_step"] == "room_task_next"
        fixed = await tool(b, "room_executor_report", instance=handle, work=[{"task_id": "fixture-unregistered"}])
        assert not fixed["pm_briefing"]["work_check"]["missing_from_report"]
        other = await tool(a, "room_executor_report", instance=sender, work=[])
        assert "fixture-unregistered" not in repr(other)
        assert (
            await tool(b, "room_post", body="test", status="request",
                       task_id="fixture-unregistered", instance=handle)
        )["ok"]
        for _ in range(2):
            assert (await tool(b, "room_rules_ack", **ack))["ok"]
        assert "rules" not in await tool(b, "room_inbox", instance=handle)
        assert (await tool(b, "room_inbox", instance=two["instance"]))[
            "required"
        ] == "room_rules_ack"
        with monkeypatch.context() as changed:
            changed.setattr("vera_mcp.office_rules.VERSION", rule["version"] + 1)
            assert (await tool(b, "room_inbox", instance=handle))["rules_outdated"]
            assert (await tool(b, "room_task_next", instance=handle))["required"] == "room_rules_ack"
        msg = (
            await tool(
                a,
                "room_post",
                instance=sender, message_id="fixture-msg",
                body="synthetic",
                status="info",
            )
        )["message"]
        assert msg["from"] == a
        await tool(b, "room_ack", consumer="shared", up_to_id=msg["id"])
        for actor, key, seen in [
            (b, "shared", True),
            (b, "other", False),
            (a, "shared", False),
        ]:
            q = await tool(actor, "room_inbox", consumer=key, instance=sender if actor == a else handle)
            assert (q["cursor"] == msg["id"]) == seen
        claim = await tool(
            a, "room_task_claim", task_id="fixture-task", session="trial", instance=sender
        )
        assert claim["ok"]
        hand = await tool(
            a,
            "room_task_handoff", instance=sender,
            task_id="fixture-task",
            fencing_token=claim["task"]["fencing_token"],
            to=b,
        )
        assert hand["ok"]
        blocked = await tool(b, "room_task_handoff_accept", task_id="fixture-task", session="receiver",
                             instance=two["instance"])
        assert not blocked["ok"] and blocked["required"] == "room_rules_ack"
        assert (await tool(b, "room_rules_ack", **{**ack, "instance": two["instance"]}))["ok"]
        blocked = await tool(b, "room_task_handoff_accept", task_id="fixture-task", session="receiver",
                             instance=two["instance"])
        assert not blocked["ok"] and blocked["required"] == "room_executor_report"
        assert (await tool(b, "room_executor_report", instance=two["instance"], work=[]))["ok"]
        new = await tool(
            b,
            "room_task_handoff_accept",
            task_id="fixture-task",
            session="receiver",
            instance=two["instance"],
        )
        assert new["ok"] and new["task"]["lease_holder"] == b
        assert new["task"]["fencing_token"] > claim["task"]["fencing_token"]
        renewed = await tool(
            b, "room_executor_register", model="fixture-3", resume=handle
        )
        assert (await tool(b, "room_rules_ack", **ack))["stale"]
        assert (await tool(b, "room_inbox", instance=renewed["instance"]))[
            "required"
        ] == "room_rules_ack"
        assert renewed["instance_id"] == one["instance_id"]
        current = renewed["instance"]
        repeat = await tool(b, "room_rules_ack", **{**ack, "instance": current})
        assert repeat["next_step"] == "room_executor_report"
        assert (await tool(b, "room_task_next", instance=current))["required"] == "room_executor_report"
