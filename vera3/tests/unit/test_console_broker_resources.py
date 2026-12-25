"""Owner routes preserve broker verbs and keep account writes same-origin."""
from __future__ import annotations

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker"


async def test_provider_and_subscription_routes(sqlite_db, monkeypatch):
    seen = []

    def broker(request):
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/code"):
            return httpx.Response(422, text="sensitive-provider-response")
        if request.url.path.endswith("/owner/login"):
            return httpx.Response(200, content="null")
        if request.url.path.endswith("/logout"):
            return httpx.Response(204)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(broker_management, "_client", lambda: httpx.AsyncClient(
        base_url="https://aib.invalid", transport=httpx.MockTransport(broker)))
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(BASE + "/providers")).status_code == 401
    async with client(app) as owner:
        path = BASE + "/subscriptions/codex-sub/owner/login"
        assert (await owner.post(path, json={}, headers={"origin": "https://other.invalid"})).status_code == 403
        assert (await owner.get(BASE + "/subscriptions/invalid/owner/login")).status_code == 422
        assert not seen
        assert (await owner.get(BASE + "/providers")).status_code == 200
        for tail in ("provider-keys", "provider-keys/1/edit", "provider-keys/1/test", "provider-keys/1/delete"):
            assert (await owner.post(BASE + "/" + tail, json={})).status_code == 200
        assert (await owner.get(BASE + "/subscriptions")).status_code == 200
        assert (await owner.get(path)).json() == {}
        out = BASE + "/subscriptions/opencode-sub/owner/logout"
        assert (await owner.post(out, json={}, headers={"origin": "https://other.invalid"})).status_code == 403
        assert (await owner.post(out, json={})).json() == {"ok": True}
        assert (await owner.post(BASE + "/subscriptions/codex-sub/owner/logout", json={})).status_code in (404, 405)
        assert (await owner.post(path, json={})).json() == {}
        error = await owner.post(BASE + "/subscription-logins/3/code", json={"code": "test-code"})
        assert error.status_code == 422
        assert "sensitive-provider-response" not in error.text and "test-code" not in error.text
        assert (await owner.post(BASE + "/subscription-logins/3/cancel", json={})).status_code == 200
    assert seen == [
        ("GET", "/management/providers"),
        ("POST", "/management/providers/keys"),
        ("PATCH", "/management/providers/keys/1"),
        ("POST", "/management/providers/keys/1/test"),
        ("DELETE", "/management/providers/keys/1"),
        ("GET", "/management/subscriptions"),
        ("GET", "/management/subscriptions/codex-sub/owner/login"),
        ("POST", "/management/subscriptions/opencode-sub/owner/logout"),
        ("POST", "/management/subscriptions/codex-sub/owner/login"),
        ("POST", "/management/subscriptions/login/3/code"),
        ("POST", "/management/subscriptions/login/3/cancel"),
    ]
