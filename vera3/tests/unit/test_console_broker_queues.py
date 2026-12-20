"""Owner console to Broker queues. Synthetic data, in-memory HTTP transport."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management as management

pytestmark = pytest.mark.asyncio
ROLLBACK = {"expected_current": 2, "to": 1, "op": "op-click-0001"}
BASE = "/console/api/studio/broker/queues"
DRAFT = {"capability": "chat:fast", "deadline_ms": 30000, "kind": "agent",
         "steps": [{"provider": "gemini", "timeout_ms": 8000}, {"provider": "groq", "timeout_ms": 8000}]}


@pytest.fixture
def broker(monkeypatch):
    key = secrets.token_hex(32)
    monkeypatch.setenv("BROKER_MANAGEMENT_KEY", key)
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "separate")
    state = {"seen": [], "reply": httpx.Response(200, json=[])}
    original = management._client

    def upstream(request):
        assert request.headers["x-console-key"] == key
        assert not {"cookie", "authorization", "x-admin-key", "x-project-key"} & request.headers.keys()
        state["seen"].append(request)
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def fake_client():
        configured = original()
        return httpx.AsyncClient(base_url=configured.base_url, headers=configured.headers,
                                 transport=httpx.MockTransport(upstream))

    monkeypatch.setattr(management, "_client", fake_client)
    return state


async def test_owner_only_and_same_origin(sqlite_db, broker):
    app = console_app()
    async with client(app, signed_in=False) as anon:
        assert (await anon.get(BASE)).status_code == 401
        assert (await anon.post(BASE + "/agent.t/versions", json=DRAFT)).status_code == 401
    async with client(app) as owner:
        other = {"origin": "https://other.invalid"}
        assert (await owner.post(BASE + "/agent.t/versions", json=DRAFT, headers=other)).status_code == 403
        assert (await owner.post(BASE + "/agent.t/rollback", json={}, headers=other)).status_code == 403
    assert broker["seen"] == []


async def test_proxies_each_action_to_management(sqlite_db, broker):
    async with client(console_app()) as owner:
        calls = [("get", BASE, None, "GET", "/management/queues"),
                 ("get", BASE + "/agent.t/stats?hours=6", None, "GET", "/management/queues/agent.t/stats"),
                 ("post", BASE + "/agent.t/versions", DRAFT, "POST", "/management/queues/agent.t/versions"),
                 ("post", BASE + "/agent.t/versions/2/check", {}, "POST", "/management/queues/agent.t/versions/2/check"),
                 ("post", BASE + "/agent.t/versions/2/activate", {"op": "act-click-0001"}, "POST", "/management/queues/agent.t/versions/2/activate"),
                 ("post", BASE + "/agent.t/rollback", ROLLBACK, "POST", "/management/queues/agent.t/rollback")]
        for verb, url, body, method, path in calls:
            broker["seen"].clear()
            reply = await (owner.get(url) if verb == "get" else owner.post(url, json=body))
            assert reply.status_code == 200, (url, reply.text)
            assert (broker["seen"][0].method, broker["seen"][0].url.path) == (method, path)
        assert json.loads(broker["seen"][0].content) == ROLLBACK


async def test_validation_and_broker_errors_are_plain_text(sqlite_db, broker):
    async with client(console_app()) as owner:
        for bad in ({**DRAFT, "steps": []}, {**DRAFT, "extra": 1}, {**DRAFT, "deadline_ms": 0},
                    {**DRAFT, "steps": [{"provider": "x", "timeout_ms": 5, "key": "secret"}]}):
            assert (await owner.post(BASE + "/agent.t/versions", json=bad)).status_code == 422
        assert (await owner.post(BASE + "/BAD NAME/versions", json=DRAFT)).status_code == 422
        broker["reply"] = httpx.Response(422, json={"detail": {"problems": ["step 2: provider gemini is already used"]}})
        reply = await owner.post(BASE + "/agent.t/versions", json=DRAFT)
        assert reply.status_code == 422 and "already used" in reply.json()["detail"]
        broker["reply"] = httpx.Response(409, json={"detail": "internal"})
        reply = await owner.post(BASE + "/agent.t/rollback", json=ROLLBACK)
        assert reply.status_code == 409 and "internal" not in reply.text
        for failure in (httpx.Response(500, text="private"), httpx.ReadTimeout("private")):
            broker["reply"] = failure
            reply = await owner.get(BASE)
            assert reply.status_code == 503 and "private" not in reply.text


async def test_not_configured(sqlite_db, monkeypatch):
    monkeypatch.delenv("BROKER_MANAGEMENT_KEY", raising=False)
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com")
    async with client(console_app()) as owner:
        assert (await owner.get(BASE)).status_code == 503


async def test_pult_reaches_only_queue_endpoints(sqlite_db, broker):
    """The facade's rights: GET/POST only, and every upstream call stays under /management/queues
    (never projects, limits, usage, admin) whatever the owner types into a path."""
    from dashboard.console import broker_queues

    methods = {m for r in broker_queues.router.routes for m in r.methods}
    assert methods == {"GET", "POST"}
    async with client(console_app()) as owner:
        for verb in ("patch", "put", "delete"):
            assert (await getattr(owner, verb)(BASE + "/agent.t")).status_code in (404, 405)
        for evil in ("..%2Fprojects", "%2e%2e/projects", "agent.t%2F..%2F..%2Fprojects", "A", "x" * 65):
            reply = await owner.post(f"{BASE}/{evil}/versions", json=DRAFT)
            assert reply.status_code in (404, 422), evil
        await owner.get(BASE)
        await owner.get(BASE + "/agent.t/stats?hours=6")
        await owner.post(BASE + "/agent.t/versions", json=DRAFT)
        await owner.post(BASE + "/agent.t/versions/1/check", json={})
        await owner.post(BASE + "/agent.t/versions/1/activate", json={"op": "act-click-0001"})
        await owner.post(BASE + "/agent.t/rollback", json=ROLLBACK)
    assert broker["seen"], "no upstream call made"
    assert all(r.url.path.startswith("/management/queues") for r in broker["seen"])
    assert {r.method for r in broker["seen"]} == {"GET", "POST"}


async def test_missing_permission_explains_which_chain_feature_is_unavailable(sqlite_db, broker):
    broker["reply"] = httpx.Response(403, json={"detail": "scope"})
    async with client(console_app()) as owner:
        listing = await owner.get(BASE)
        check = await owner.post(BASE + "/agent.t/versions/1/check", json={})
        for reply in (listing, check):
            assert reply.status_code == 403
            assert reply.json()["detail"] == "Просмотр и проверка цепочек ещё не подключены."
        for url, body in ((BASE + "/agent.t/versions", DRAFT), (BASE + "/agent.t/versions/1/activate", {"op": "act-click-0001"}),
                          (BASE + "/agent.t/rollback", ROLLBACK)):
            reply = await owner.post(url, json=body)
            assert reply.status_code == 403
            assert reply.json()["detail"] == "Редактирование цепочек включится после выпуска."
    broker["reply"] = httpx.Response(409, json={"detail": "system"})
    async with client(console_app()) as owner:
        reply = await owner.post(BASE + "/chat-fast/versions/1/activate", json={"op": "act-click-0001"})
        assert reply.status_code == 409 and "системная" in reply.text


async def test_rollback_needs_both_versions_and_forwards_them(sqlite_db, broker):
    """A repeated click must carry the same pair, so the Broker can tell a retry from a new request."""
    async with client(console_app()) as owner:
        for bad in ({}, {"to": 1}, {"expected_current": 2}, {"expected_current": -1, "to": 1},
                    {"expected_current": 2, "to": 1}, {**ROLLBACK, "op": "x"}, {**ROLLBACK, "op": "bad op!"}):
            assert (await owner.post(BASE + "/agent.t/rollback", json=bad)).status_code == 422
        assert broker["seen"] == []
        await owner.post(BASE + "/agent.t/rollback", json=ROLLBACK)
    assert json.loads(broker["seen"][0].content) == ROLLBACK


async def test_activate_forwards_its_operation_id(sqlite_db, broker):
    async with client(console_app()) as owner:
        assert (await owner.post(BASE + "/agent.t/versions/1/activate", json={"op": "x"})).status_code == 422
        await owner.post(BASE + "/agent.t/versions/1/activate", json={"op": "act-click-0001"})
    assert json.loads(broker["seen"][0].content) == {"op": "act-click-0001"}
