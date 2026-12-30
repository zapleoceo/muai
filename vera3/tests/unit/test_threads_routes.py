"""Owner controls and signed Meta deauthorization/data deletion endpoints."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest
import pytest_asyncio
from console_kit import console_app
from dashboard.console import session, threads_routes
from threads_kit import ThreadsServer
from vera_shared.threads import repo
from vera_shared.threads.api import CALLBACK, ThreadsAPI

pytestmark = pytest.mark.asyncio
ORIGIN = {"Origin": "https://my.zapleo.com"}


def signed(user: str = "42", secret: str = "app-secret-value", algorithm: str = "HMAC-SHA256") -> str:
    payload = base64.urlsafe_b64encode(json.dumps({
        "user_id": user, "algorithm": algorithm, "issued_at": time.time(),
    }).encode()).decode().rstrip("=")
    signature = hmac.digest(secret.encode(), payload.encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(signature).decode().rstrip("=") + "." + payload


@pytest_asyncio.fixture
async def routes(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", "test-key-" * 8)
    app = console_app()
    app.dependency_overrides[session.require_console] = lambda: None
    server = ThreadsServer()
    async with server.client() as provider:
        app.dependency_overrides[threads_routes.threads_api] = lambda: ThreadsAPI(provider)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="https://my.zapleo.com") as client:
            yield app, client, server


async def test_owner_authentication_and_csrf(routes):
    app, client, server = routes
    app.dependency_overrides.pop(session.require_console)
    for path in ("status", "probe", "connect", "secret"):
        response = await client.request("GET" if path == "status" else "POST",
                                        "/console/threads/" + path, json={"secret": "value"})
        assert response.status_code == 401
    app.dependency_overrides[session.require_console] = lambda: None
    assert (await client.post("/console/threads/secret", json={"secret": "value"})).status_code == 403
    assert not server.calls


async def test_secret_connect_callback_and_probe(routes):
    _, client, server = routes
    response = await client.post("/console/threads/secret", json={"secret": "app-secret-value"}, headers=ORIGIN)
    assert response.json() == {"saved": True}
    response = await client.post("/console/threads/connect", headers=ORIGIN)
    assert "HttpOnly" in response.headers["set-cookie"] and "Secure" in response.headers["set-cookie"]
    state = httpx.URL(response.json()["url"]).params["state"]
    response = await client.get(CALLBACK, params={"state": state, "code": "code"})
    assert response.status_code == 303
    assert response.headers["location"] == session.console_base_url() + "/#connectors"
    assert (await client.get("/console/threads/status")).json()["connected"]
    response = await client.post("/console/threads/probe", headers=ORIGIN)
    assert response.status_code == 200 and len(response.json()["posts"]) == 3
    assert all(c[0] == "GET" for c in server.calls[4:])
    assert "long-token" not in response.text


@pytest.mark.parametrize("params", [{}, {"state": "wrong", "code": "code"}, {"error": "denied"}])
async def test_callback_requires_browser_bound_state(routes, params):
    _, client, server = routes
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 400
    assert not server.calls


@pytest.mark.parametrize("endpoint", ["deauthorize", "delete"])
async def test_signed_callbacks_delete_token_without_console_session(routes, endpoint):
    app, client, _ = routes
    app.dependency_overrides.pop(session.require_console)
    await repo.swap(repo.APP, 0, {"secret": "app-secret-value"})
    await repo.swap(repo.GRANT, 0, {"access_token": "long-token", "user_id": "42"})
    for _ in range(2):
        response = await client.post("/console/threads/" + endpoint, data={"signed_request": signed()})
        assert response.status_code == 200
    assert (await repo.snapshot(repo.GRANT))[1] is None
    if endpoint == "delete":
        result = response.json()
        assert set(result) == {"url", "confirmation_code"}
        assert result["confirmation_code"] in result["url"]
        status = await client.get(result["url"])
        assert status.status_code == 200 and "удалены" in status.text
        assert (await client.get("/console/threads/delete?confirmation=unknown")).status_code == 404


@pytest.mark.parametrize("endpoint", ["deauthorize", "delete"])
@pytest.mark.parametrize("owner", [False, True])
@pytest.mark.parametrize("value", ["", "broken", signed(secret="wrong"), signed(algorithm="none")])
async def test_invalid_meta_signature_does_not_delete_credentials(routes, endpoint, owner, value):
    app, client, _ = routes
    if not owner:
        app.dependency_overrides.pop(session.require_console)
    await repo.swap(repo.APP, 0, {"secret": "app-secret-value"})
    await repo.swap(repo.GRANT, 0, {"access_token": "long-token", "user_id": "42"})
    response = await client.post("/console/threads/" + endpoint, data={"signed_request": value})
    assert response.status_code == 403
    assert (await repo.snapshot(repo.GRANT))[1]["access_token"] == "long-token"
