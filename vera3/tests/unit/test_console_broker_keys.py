"""Owner console to Broker provider keys. Synthetic data, in-memory HTTP transport only."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management as management

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker/keys"
SECRET = "sk-test-" + "q" * 24
KEY = {"id": 7, "provider": "elevenlabs", "label": "main", "tier": "paid", "scopes": ["llm:speech"],
       "is_active": True, "is_alive": True, "is_reserve": False, "account_id": None,
       "daily_cost_cap_usd": 2.0, "monthly_cost_cap_usd": None, "manual_req_limit": None,
       "manual_tok_limit": None, "manual_tok_in_limit": None, "manual_tok_out_limit": None,
       "daily_used": 3, "daily_cost_used_usd": 0.1, "monthly_cost_used_usd": 0.5,
       "total_cost_usd": 1.5, "error_count": 0, "last_error": None, "cooldown_until": None,
       "last_used_at": None, "last_alive_check_at": None, "created_at": "2026-12-18T00:00:00",
       "version": "a" * 64}
CATALOGUE = [{"provider": "elevenlabs", "paid": True, "routed": True, "scopes": ["llm:speech"],
              "models": {"speech": "elevenlabs/eleven_multilingual_v2"}, "probe": True,
              "needs_account_id": False}]


@pytest.fixture
def broker(monkeypatch):
    key = secrets.token_hex(32)
    monkeypatch.setenv("BROKER_MANAGEMENT_KEY", key)
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "separate")
    state = {"seen": [], "reply": None}

    def upstream(request):
        assert request.headers["x-console-key"] == key
        state["seen"].append(request)
        return state["reply"]

    original = management._client

    def fake_client():
        configured = original()
        return httpx.AsyncClient(base_url=configured.base_url, headers=configured.headers,
                                 transport=httpx.MockTransport(upstream))
    monkeypatch.setattr(management, "_client", fake_client)
    return state


async def test_keys_require_the_owner(sqlite_db, broker):
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.get(BASE)).status_code == 401
        assert (await anon.post(BASE, json={})).status_code == 401
    async with client(console_app()) as owner:
        res = await owner.post(BASE + "/7/test", headers={"origin": "https://other.invalid"})
        assert res.status_code == 403
    assert broker["seen"] == []


async def test_list_and_catalogue_drop_unknown_fields(sqlite_db, broker):
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(200, json=[{**KEY, "token": SECRET}])
        res = await owner.get(BASE)
        assert res.json() == [KEY] and SECRET not in res.text
        broker["reply"] = httpx.Response(200, json=CATALOGUE)
        assert (await owner.get(BASE + "/catalogue")).json() == CATALOGUE
        assert broker["seen"][-1].url.path == "/management/keys/catalogue"


async def test_create_forwards_the_secret_once_and_never_returns_it(sqlite_db, broker):
    body = {"provider": "elevenlabs", "label": "main", "token": SECRET, "tier": "paid",
            "scopes": ["llm:speech"], "daily_cost_cap_usd": 2}
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(201, json={**KEY, "token": SECRET})
        res = await owner.post(BASE, json=body)
        assert res.status_code == 200 and SECRET not in res.text
        sent = broker["seen"][-1]
        assert sent.method == "POST" and json.loads(sent.content) == body
        for bad in ({**body, "token": "short"}, {**body, "scopes": []}, {**body, "extra": 1},
                    {**body, "provider": "Bad Name"}, {**body, "daily_cost_cap_usd": -1}):
            res = await owner.post(BASE, json=bad)
            assert res.status_code == 422 and SECRET not in res.text
        for status in (403, 409, 422, 500, 401):
            broker["reply"] = httpx.Response(status, text=f"private {SECRET}")
            res = await owner.post(BASE, json=body)
            assert res.status_code == (status if status in (403, 409, 422) else 503)
            assert SECRET not in res.text and "private" not in res.text


async def test_change_delete_and_test(sqlite_db, broker):
    async with client(console_app()) as owner:
        assert (await owner.post(BASE + "/7", json={"version": KEY["version"]})).status_code == 422
        broker["reply"] = httpx.Response(200, json={**KEY, "is_active": False})
        res = await owner.post(BASE + "/7", json={"version": KEY["version"], "is_active": False})
        assert res.json()["is_active"] is False
        sent = broker["seen"][-1]
        assert sent.method == "PATCH" and sent.url.path == "/management/keys/7"
        assert json.loads(sent.content) == {"version": KEY["version"], "is_active": False}
        broker["reply"] = httpx.Response(200, json=KEY)
        await owner.post(BASE + "/7", json={"version": KEY["version"], "token": SECRET})
        assert json.loads(broker["seen"][-1].content)["token"] == SECRET
        broker["reply"] = httpx.Response(204)
        assert (await owner.post(BASE + "/7/delete", json={"version": KEY["version"]})).json() == {"deleted": 7}
        sent = broker["seen"][-1]
        assert sent.method == "DELETE" and sent.url.params["version"] == KEY["version"]
        verdict = {"id": 7, "verdict": "alive", "http_status": 200, "hint": "",
                   "balances": [{"scope": "W", "available": 12.5}]}
        broker["reply"] = httpx.Response(200, json=verdict)
        assert (await owner.post(BASE + "/7/test")).json() == verdict


async def test_missing_scopes_explain_the_fix(sqlite_db, broker):
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(403, text="Not permitted")
        res = await owner.get(BASE)
        assert res.status_code == 503 and "keys:read" in res.json()["detail"]
