"""Owner console to Broker. Only synthetic data and an in-memory HTTP transport."""
from __future__ import annotations

import json
import secrets

import httpx
import pytest
from broker_kit import upstream
from console_kit import client, console_app
from dashboard.console import broker_api

pytestmark = pytest.mark.asyncio
LIST = "/console/api/studio/broker/projects"
EDIT = LIST + "/1/limits"
PROJECT = {"id": 1, "name": "Atlas", "version": "0" * 64, "is_active": True,
           "daily_cost_cap_usd": 1.0, "monthly_cost_cap_usd": 38.0,
           "total_request_cap": 94, "total_requests_used": 11}
BODY = {"version": PROJECT["version"], "daily_cost_cap_usd": 0}


async def test_limits_require_owner_and_config(sqlite_db, monkeypatch):
    app = console_app()
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.delenv("BROKER_MANAGEMENT_KEY", raising=False)
    async with client(app, signed_in=False) as anon:
        assert (await anon.get(LIST)).status_code == 401
        assert (await anon.post(EDIT, json=BODY)).status_code == 401
    async with client(app) as owner:
        assert (await owner.get(LIST)).status_code == 503
        assert (await owner.post(EDIT, json=BODY)).status_code == 503
        assert (await owner.post(EDIT, json=BODY, headers={"origin": "https://other.invalid"})).status_code == 403
        key = secrets.token_hex(32)
        monkeypatch.setenv("BROKER_PROJECT_KEY", key)
        monkeypatch.setenv("BROKER_MANAGEMENT_KEY", key)
        assert (await owner.get(LIST)).status_code == 503
        monkeypatch.setenv("BROKER_PROJECT_KEY", "different")
        monkeypatch.setenv("BROKER_URL", "https://other.invalid")
        assert (await owner.get(LIST)).status_code == 503
        for invalid in ({"version": PROJECT["version"]}, {**BODY, "is_active": False},
                        {**BODY, "total_request_cap": True}, {**BODY, "daily_cost_cap_usd": None},
                        {**BODY, "monthly_cost_cap_usd": -1}, {**BODY, "total_request_cap": 2**31}):
            assert (await owner.post(EDIT, json=invalid)).status_code == 422


async def test_management_proxy_filters_both_directions(sqlite_db, monkeypatch):
    seen = []
    reply = httpx.Response(200, json=[{**PROJECT, "unexpected": "private"}])

    def broker(request):
        assert request.headers["x-console-key"] == key
        assert not {"cookie", "authorization", "x-admin-key", "x-project-key"} & request.headers.keys()
        assert request.url.host == "aib.zapleo.com" and request.url.scheme == "https"
        seen.append(request)
        if reply is None:
            raise httpx.ReadTimeout("private")
        return reply

    key = upstream(monkeypatch, broker)
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com/")
    async with client(console_app()) as owner:
        res = await owner.get(LIST)
        assert res.json() == [PROJECT] and res.headers["cache-control"] == "no-store"
        assert key not in res.text
        assert seen[-1].method == "GET" and seen[-1].url.path == "/management/projects"
        reply = httpx.Response(200, json={**PROJECT, **BODY, "extra": "private"})
        saved = await owner.post(EDIT, json=BODY)
        assert saved.json() == {**PROJECT, **BODY}
        assert seen[-1].method == "PATCH" and seen[-1].url.path == "/management/projects/1/limits"
        assert json.loads(seen[-1].content) == BODY
        pool = broker_api._held[2]
        assert not pool.follow_redirects and not pool.trust_env
        for status in (401, 403, 404, 409, 422, 429, 500, 302, 204):
            reply = httpx.Response(status, text="private", headers={"Location": "https://other.invalid"})
            res = await owner.post(EDIT, json=BODY)
            # one table for every Broker section: 401, redirects, 5xx and an empty 204 are 503
            assert res.status_code == (status if status in {403, 404, 409, 422, 429} else 503)
            assert "private" not in res.text
            listed = await owner.get(LIST)
            assert listed.status_code == (status if status in {403, 404, 409, 422, 429} else 503)
            assert "private" not in listed.text
        for invalid in (httpx.Response(200, json={**PROJECT, "id": 2}), httpx.Response(200, json={}), None):
            reply = invalid
            assert (await owner.post(EDIT, json=BODY)).status_code == 503
            assert (await owner.get(LIST)).status_code == 503
