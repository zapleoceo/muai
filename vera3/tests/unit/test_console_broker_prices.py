"""Owner console to Broker price table. Synthetic data, in-memory HTTP transport only."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management as management

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker/prices"
ROW = {"provider": "vivix", "model": "vivix-a1", "variant": "720p", "unit": "usd_per_second",
       "usd_per_unit": None, "source": "not published", "note": "цена не задана",
       "effective_date": None, "version": "a" * 64}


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


async def test_prices_read_and_edit(sqlite_db, broker):
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.get(BASE)).status_code == 401
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(200, json=[{**ROW, "private": "x"}])
        assert (await owner.get(BASE)).json() == [{**ROW, "settled_jobs": None}]
        path = BASE + "/vivix/vivix-a1/720p"
        assert (await owner.post(path, json={"version": ROW["version"]})).status_code == 422
        broker["reply"] = httpx.Response(200, json={**ROW, "usd_per_unit": 0.05, "settled_jobs": 2})
        body = {"version": ROW["version"], "usd_per_unit": 0.05, "effective_date": "2026-12-18"}
        saved = await owner.post(path, json=body)
        assert saved.json()["settled_jobs"] == 2
        sent = broker["seen"][-1]
        assert sent.method == "PATCH" and sent.url.path == "/management/prices/vivix/vivix-a1/720p"
        assert json.loads(sent.content) == body
        assert (await owner.post(BASE + "/Bad Name/x/y", json=body)).status_code in (404, 422)
        assert (await owner.post(path, json=body, headers={"origin": "https://other.invalid"})).status_code == 403
        broker["reply"] = httpx.Response(409, text="private")
        res = await owner.post(path, json=body)
        assert res.status_code == 409 and "private" not in res.text
