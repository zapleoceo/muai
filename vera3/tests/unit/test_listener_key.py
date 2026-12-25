"""Ключ слушателя (VOI-11): открывает только адреса слушателя, общий секрет живёт без него."""
from __future__ import annotations

import inspect
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, Header
from gateway import voice
from gateway.app import create_app
from gateway.auth import LISTENER_ROUTES, check_listener_key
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


KEY_CHECKS = ("check_listener_key", "check_voice_listener_token", "voice_listener_token")


def _flat(routes) -> Iterator:
    """Новый FastAPI держит подключённый роутер одним элементом, прежний — раскрывал сам."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is None:
            yield route
        else:
            yield from _flat(inner.routes)


def _calls(dependant) -> Iterator:
    yield dependant.call
    for child in dependant.dependencies:
        yield from _calls(child)


def _routes(app: FastAPI) -> dict[tuple[str, str], str]:
    """(метод, адрес) → исходник обработчика и его зависимостей."""
    found = {}
    for route in _flat(app.routes):
        dependant = getattr(route, "dependant", None)
        if dependant is not None:
            source = "\n".join(inspect.getsource(call) for call in _calls(dependant))
            for method in route.methods:
                found[method, route.path] = source
    return found


def _takes_key(app: FastAPI) -> set[tuple[str, str]]:
    return {key for key, source in _routes(app).items()
            if any(name in source for name in KEY_CHECKS)}


def test_every_route_of_the_gateway_is_seen():
    """Схема API собирается самим FastAPI: обход маршрутов обязан видеть не меньше."""
    app = create_app()
    schema = {(method.upper(), path) for path, item in app.openapi()["paths"].items()
              for method in item}
    assert ("POST", "/v1/memory/find") in schema
    assert schema <= set(_routes(app))


def test_the_listener_key_is_taken_only_where_the_listener_goes():
    """Список закреплён по коду слушателя: sender, command_outbox, device._presence."""
    assert _takes_key(create_app()) == LISTENER_ROUTES == {
        ("POST", "/v1/voice/session"), ("POST", "/v1/voice/command"),
        ("PUT", "/v1/voice/command/{command_id}/audio"), ("POST", "/v1/voice/status")}


def test_an_extra_route_with_the_key_is_noticed():
    inner, outer, app = APIRouter(), APIRouter(), create_app()

    @inner.get("/extra/body")
    async def in_body(authorization: str | None = Header(default=None)) -> bool:
        return check_listener_key(authorization)

    def dependency(authorization: str | None = Header(default=None)) -> bool:
        return check_listener_key(authorization)

    @inner.get("/extra/dependency")
    async def in_dependency(ok: bool = Depends(dependency)) -> bool:
        return ok

    outer.include_router(inner)
    app.include_router(outer)
    assert _takes_key(app) - LISTENER_ROUTES == {
        ("GET", "/extra/body"), ("GET", "/extra/dependency")}


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/v1/memory/find", {"q": "что обещал"}),
    ("POST", "/v1/search", {"q": "что обещал"}),
    ("GET", "/v1/events/recent", None),
    ("GET", "/v1/entity/context?name=Анна", None),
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
