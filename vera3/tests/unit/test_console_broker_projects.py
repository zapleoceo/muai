"""Owner console to Broker projects: create, settings, one-time key, removal, instance settings."""
from __future__ import annotations

import json

import httpx
import pytest
from console_kit import client, console_app
from test_console_broker_keys import broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker"
KEY = "aib_prj_" + "k" * 43
PROJECT = {"id": 3, "name": "Atlas", "is_active": True, "daily_cost_cap_usd": 0.0,
           "monthly_cost_cap_usd": None, "total_request_cap": None, "total_requests_used": 0,
           "version": "b" * 64, "owner_email": None, "allowed_scopes": ["llm:chat"],
           "self_signup": False, "created_at": "2026-12-18T00:00:00"}


async def test_owner_and_origin_only(sqlite_db, broker):  # noqa: F811
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.post(BASE + "/projects", json={})).status_code == 401
        assert (await anon.get(BASE + "/settings")).status_code == 401
    async with client(console_app()) as owner:
        res = await owner.post(BASE + "/projects/3/delete", json={"version": "b" * 64},
                               headers={"origin": "https://other.invalid"})
        assert res.status_code == 403
    assert broker["seen"] == []


async def test_create_and_rotate_relay_the_key_once(sqlite_db, broker):  # noqa: F811
    body = {"name": "Atlas", "allowed_scopes": ["llm:chat"], "daily_cost_cap_usd": 0}
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(201, json={"project": {**PROJECT, "project_key_hash": "x"}, "key": KEY})
        res = await owner.post(BASE + "/projects", json=body)
        assert res.json() == {"project": PROJECT, "key": KEY}
        sent = broker["seen"][-1]
        assert (sent.method, sent.url.path, json.loads(sent.content)) == ("POST", "/management/projects", body)
        for bad in ({**body, "daily_cost_cap_usd": None}, {**body, "allowed_scopes": []},
                    {**body, "owner_email": "nope"}, {**body, "extra": 1}):
            assert (await owner.post(BASE + "/projects", json=bad)).status_code == 422
        broker["reply"] = httpx.Response(200, json={"project": PROJECT, "key": "not-a-key"})
        res = await owner.post(BASE + "/projects/3/rotate-key", json={"version": "b" * 64})
        assert res.status_code == 503 and "not-a-key" not in res.text
        assert broker["seen"][-1].url.params["version"] == "b" * 64
        broker["reply"] = httpx.Response(409, text="private " + KEY)
        res = await owner.post(BASE + "/projects/3/rotate-key", json={"version": "b" * 64})
        assert res.status_code == 409 and KEY not in res.text


async def test_settings_edit_delete_and_scope_hint(sqlite_db, broker):  # noqa: F811
    async with client(console_app()) as owner:
        assert (await owner.post(BASE + "/projects/3/settings", json={"version": "b" * 64})).status_code == 422
        broker["reply"] = httpx.Response(200, json={**PROJECT, "name": "Atlas 2"})
        res = await owner.post(BASE + "/projects/3/settings", json={"version": "b" * 64, "name": "Atlas 2"})
        assert res.json()["name"] == "Atlas 2"
        sent = broker["seen"][-1]
        assert (sent.method, json.loads(sent.content)) == ("PATCH", {"version": "b" * 64, "name": "Atlas 2"})
        broker["reply"] = httpx.Response(204)
        assert (await owner.post(BASE + "/projects/3/delete", json={"version": "b" * 64})).json() == {"deleted": 3}
        assert broker["seen"][-1].method == "DELETE"
        broker["reply"] = httpx.Response(503)
        res = await owner.get(BASE + "/settings")
        assert res.status_code == 503 and "projects:read" in res.json()["detail"]
        facts = {"version": "1.2", "public_host": "aib.zapleo.com", "global_daily_cap_usd": 20,
                 "usage_retention_days": 120, "project_scopes": ["llm:chat", "llm:agent"]}
        broker["reply"] = httpx.Response(200, json=facts)
        assert (await owner.get(BASE + "/settings")).json() == facts
