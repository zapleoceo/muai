"""Ключ слушателя (VOI-11): открывает только адреса слушателя, общий секрет живёт без него."""
from __future__ import annotations

import inspect
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.routing import APIRoute
from gateway import voice
from gateway.app import create_app
from gateway.auth import LISTENER_ROUTES
from gateway.config import get_settings

SECRET = "test-internal-secret"
TOKEN = "test-listener-key-value"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
SESSION = {"started_at": "2026-12-25T10:00:00+00:00",
           "ended_at": "2026-12-25T10:05:00+00:00", "app": "zoom.exe",
           "utterances": [{"at": 0.0, "stream": "mic", "text": "привет"}]}


@pytest.fixture(autouse=True)
def _listener_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "voice_listener_token", TOKEN)


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://gw")


def command(command_id: str = "vc-key1") -> dict[str, str]:
    return {"command_id": command_id, "instruction": "проверь отчёт",
            "spoken_at": datetime.now(UTC).isoformat()}


def _routes() -> dict[tuple[str, str], str]:
    found = {}
    for route in create_app().routes:
        if isinstance(route, APIRoute):
            source = inspect.getsource(route.endpoint)
            for method in route.methods:
                found[(method, route.path)] = source
    return found


def test_the_listener_routes_are_exactly_where_the_listener_goes():
    """Список закреплён по коду слушателя: sender, command_outbox, device._presence."""
    routes = _routes()
    takes_key = {key for key, src in routes.items()
                 if "check_listener_key" in src or "check_voice_listener_token" in src}
    assert takes_key == LISTENER_ROUTES
    assert LISTENER_ROUTES <= set(routes)


def test_no_other_route_reads_the_listener_key():
    for key, source in _routes().items():
        if key not in LISTENER_ROUTES:
            assert "voice_listener_token" not in source and "check_listener_key" not in source, key


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/v1/memory/find", {"q": "что обещал"}),
    ("POST", "/v1/search", {"q": "что обещал"}),
    ("GET", "/v1/events/recent", None),
    ("GET", "/v1/entity/context?name=Вадим", None),
    ("GET", "/api/events/1", None),
    ("POST", "/v1/memory/remember", {"text": "чужой факт"}),
    ("POST", "/v1/claude/remember", {"text": "чужой факт"}),
    ("POST", "/event/telegram", {"source": "telegram", "source_event_id": "x1",
                                 "occurred_at": "2026-12-25T10:00:00Z", "content_text": "чужое"}),
    ("POST", "/v1/location/owntracks", {"_type": "location", "lat": 1.0, "lon": 2.0, "tst": 1}),
    ("POST", "/v1/location/devices", {"device_id": "x", "kind": "listener"}),
    ("POST", "/v1/location/purge", None),
], ids=["memory-find", "search", "recent", "entity", "event-read", "remember",
        "claude-remember", "event-write", "owntracks", "location-device", "location-purge"])
async def test_the_listener_key_opens_no_memory_place_or_event_write(method, path, body):
    async with client() as c:
        r = await c.request(method, path, json=body, headers=BEARER)
    assert r.status_code == 401, (path, r.status_code, r.text)
    assert TOKEN not in r.text


@pytest.mark.asyncio
async def test_presence_takes_the_key(sqlite_db):
    async with client() as c:
        assert (await c.post("/v1/voice/status", content=b"", headers=BEARER)).status_code == 204


@pytest.mark.asyncio
async def test_command_takes_the_key(sqlite_db):
    async with client() as c:
        r = await c.post("/v1/voice/command", json=command(), headers=BEARER)
    assert r.status_code == 200 and r.json()["event_id"] is not None


@pytest.mark.asyncio
async def test_session_takes_the_key(monkeypatch):
    async def seen(_src_id):
        return 7

    monkeypatch.setattr(voice, "find_voice_event", seen)
    async with client() as c:
        r = await c.post("/v1/voice/session", json=SESSION, headers=BEARER)
    assert r.status_code == 200 and r.json()["deduped"] is True


@pytest.mark.asyncio
async def test_without_the_key_the_old_secret_still_works(sqlite_db, monkeypatch):
    """Выкладка ничего не требует: слушатель без ключа шлёт X-Internal-Secret, как раньше."""
    async def seen(_src_id):
        return 7

    monkeypatch.setattr(voice, "find_voice_event", seen)
    old = {"X-Internal-Secret": SECRET}
    async with client() as c:
        presence = await c.post("/v1/voice/status", content=b"", headers=old)
        sent = await c.post("/v1/voice/command", json=command("vc-key2"), headers=old)
        session = await c.post("/v1/voice/session", json=SESSION, headers=old)
    assert (presence.status_code, sent.status_code, session.status_code) == (204, 200, 200)
    monkeypatch.setattr(get_settings(), "voice_listener_token", "")
    async with client() as c:
        assert (await c.post("/v1/voice/status", content=b"", headers=old)).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["Bearer wrong", f"Basic {TOKEN}", f"Bearer {TOKEN}x", "Bearer "])
async def test_a_wrong_key_is_refused_even_next_to_the_secret(sqlite_db, auth):
    """Предъявлен ключ — решает только он: неверный не откатывается на общий секрет."""
    headers = {"Authorization": auth, "X-Internal-Secret": SECRET}
    async with client() as c:
        replies = [await c.post("/v1/voice/status", content=b"", headers=headers),
                   await c.post("/v1/voice/command", json=command("vc-key3"), headers=headers),
                   await c.post("/v1/voice/session", json=SESSION, headers=headers)]
    for r in replies:
        assert r.status_code == 401 and TOKEN not in r.text


@pytest.mark.asyncio
async def test_a_key_the_server_does_not_have_is_refused(sqlite_db, monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "voice_listener_token", "")
    async with client() as c:
        r = await c.post("/v1/voice/status", content=b"", headers=BEARER)
    assert r.status_code == 401
    assert TOKEN not in r.text and TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_neither_key_nor_secret_is_401(sqlite_db):
    async with client() as c:
        r = await c.post("/v1/voice/command", json=command("vc-key4"))
    assert r.status_code == 401
