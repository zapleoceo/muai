"""Owner console to Broker queues. Synthetic data, in-memory HTTP transport."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management as management

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker/queues"
SETTINGS = {"expected_current": None, "op": "a" * 32, "capability": "chat:fast", "deadline_ms": 30000, "kind": "agent",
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
        assert (await anon.post(BASE + "/agent.t/save", json=SETTINGS)).status_code == 401
    async with client(app) as owner:
        other = {"origin": "https://other.invalid"}
        assert (await owner.post(BASE + "/agent.t/save", json=SETTINGS, headers=other)).status_code == 403
    assert broker["seen"] == []


async def test_proxies_settings_and_a_new_or_existing_chain_precondition(sqlite_db, broker):
    async with client(console_app()) as owner:
        listing = await owner.get(BASE)
        stats = await owner.get(BASE + "/agent.t/stats?hours=6")
        assert listing.status_code == stats.status_code == 200
        assert broker["seen"][-1].url.params["hours"] == "6"
        for expected_current in (None, 0, 2):
            settings = {**SETTINGS, "expected_current": expected_current}
            reply = await owner.post(BASE + "/agent.t/save", json=settings)
            assert reply.status_code == 200
            sent = broker["seen"][-1]
            assert (sent.method, sent.url.path) == ("POST", "/management/queues/agent.t/save")
            assert json.loads(sent.content) == {**settings, "data_policy": "personal_ok", "json_required": False}


async def test_validation_and_broker_errors_are_plain_text(sqlite_db, broker):
    async with client(console_app()) as owner:
        required = {key: value for key, value in SETTINGS.items() if key != "expected_current"}
        for bad in (required, {**SETTINGS, "expected_current": -1}, {**SETTINGS, "op": "short"},
                    {**SETTINGS, "steps": []}, {**SETTINGS, "extra": 1}, {**SETTINGS, "deadline_ms": 0},
                    {**SETTINGS, "steps": [{"provider": "x", "timeout_ms": 5, "key": "secret"}]}):
            assert (await owner.post(BASE + "/agent.t/save", json=bad)).status_code == 422
        assert (await owner.post(BASE + "/BAD NAME/save", json=SETTINGS)).status_code == 422
        assert broker["seen"] == []
        broker["reply"] = httpx.Response(422, json={"detail": {"problems": ["step 2: provider gemini is already used"]}})
        reply = await owner.post(BASE + "/agent.t/save", json=SETTINGS)
        assert reply.status_code == 422 and "already used" in reply.json()["detail"]
        broker["reply"] = httpx.Response(409, json={"detail": "internal"})
        reply = await owner.post(BASE + "/agent.t/save", json=SETTINGS)
        assert reply.status_code == 409 and "Обновите список" in reply.json()["detail"] and "internal" not in reply.text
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
    """Only authorized reads and the save action reach the broker facade."""
    from dashboard.console import broker_queues

    methods = {m for r in broker_queues.router.routes for m in r.methods}
    assert methods == {"GET", "POST"}
    async with client(console_app()) as owner:
        for verb in ("patch", "put", "delete"):
            assert (await getattr(owner, verb)(BASE + "/agent.t")).status_code in (404, 405)
        for evil in ("..%2Fprojects", "%2e%2e/projects", "agent.t%2F..%2F..%2Fprojects", "A", "x" * 65):
            reply = await owner.post(f"{BASE}/{evil}/save", json=SETTINGS)
            assert reply.status_code in (404, 422), evil
        for old_action in ("versions", "versions/1/check", "versions/1/activate", "rollback"):
            assert (await owner.post(f"{BASE}/agent.t/{old_action}", json=SETTINGS)).status_code in (404, 405)
        await owner.get(BASE)
        await owner.get(BASE + "/agent.t/stats?hours=6")
        await owner.post(BASE + "/agent.t/save", json=SETTINGS)
    assert [r.url.path for r in broker["seen"]] == [
        "/management/queues", "/management/queues/agent.t/stats", "/management/queues/agent.t/save",
    ]
    assert {r.method for r in broker["seen"]} == {"GET", "POST"}


async def test_missing_permission_explains_which_chain_feature_is_unavailable(sqlite_db, broker):
    broker["reply"] = httpx.Response(403, json={"detail": "scope"})
    async with client(console_app()) as owner:
        listing = await owner.get(BASE)
        assert listing.status_code == 403
        assert listing.json()["detail"] == "Просмотр цепочек ещё не подключён."
        saved = await owner.post(BASE + "/agent.t/save", json=SETTINGS)
        assert saved.status_code == 403
        assert saved.json()["detail"] == "Редактирование цепочек включится после выпуска."


async def test_an_agent_chain_is_saved_without_a_request_type_and_a_deadline(sqlite_db, broker):
    settings = {k: v for k, v in SETTINGS.items() if k not in ("capability", "deadline_ms")}
    async with client(console_app()) as owner:
        assert (await owner.post(BASE + "/agent.t/save", json=settings)).status_code == 200
        assert not {"capability", "deadline_ms"} & json.loads(broker["seen"][-1].content).keys()
        # an older Broker still requires both: the refusal says why nothing was saved
        broker["reply"] = httpx.Response(422, json={"detail": [
            {"type": "missing", "loc": ["body", "capability"], "msg": "Field required"}]})
        reply = await owner.post(BASE + "/agent.t/save", json=settings)
        assert reply.status_code == 422 and "Брокер ещё не обновлён" in reply.json()["detail"]
        for detail in ([{"type": "missing", "loc": ["body", "op"]}], ["odd"], [{"type": "missing", "loc": []}], "text"):
            broker["reply"] = httpx.Response(422, json={"detail": detail})
            reply = await owner.post(BASE + "/agent.t/save", json=settings)
            assert reply.status_code == 422 and "не обновлён" not in reply.json()["detail"]
