"""The model list facade: owner session, same-origin writes, words for refusals."""
from __future__ import annotations

import json

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker/models"
ADD = {"provider": "gemini", "model": "fixture-model",
       "abilities": {"text": True, "vision": False, "tools": False,
                     "embeddings": False}}
PROVIDER = {"base_url": "https://llm.example.com/v1", "key_id": 3}


def upstream(monkeypatch, handler):
    monkeypatch.setattr(broker_management, "_client", lambda: httpx.AsyncClient(
        base_url="https://aib.invalid", transport=httpx.MockTransport(handler)))


async def test_routes_keep_verbs_and_bodies(sqlite_db, monkeypatch):
    seen = []

    def broker(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return httpx.Response(201 if request.method == "POST" else 200,
                              json={"models": [], "providers": []})

    upstream(monkeypatch, broker)
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(BASE)).status_code == 401
        assert (await guest.post(BASE, json=ADD)).status_code == 401
    async with client(app) as owner:
        foreign = {"origin": "https://other.invalid"}
        for path in ("", "/edit", "/probe", "/providers/fixture"):
            reply = await owner.post(BASE + path, json={}, headers=foreign)
            assert reply.status_code == 403
        assert not seen
        assert (await owner.get(BASE)).status_code == 200
        assert (await owner.post(BASE, json=ADD)).status_code == 200
        change = {"id": "gemini/fixture-model", "enabled": False}
        assert (await owner.post(BASE + "/edit", json=change)).status_code == 200
        probe = {"id": "gemini/fixture-model"}
        assert (await owner.post(BASE + "/probe", json=probe)).status_code == 200
        saved = await owner.post(BASE + "/providers/fixture", json=PROVIDER)
        assert saved.status_code == 200
    root = "/management/models"
    assert [(method, path) for method, path, _ in seen] == [
        ("GET", root), ("POST", root), ("PATCH", root),
        ("POST", root + "/probe"), ("PUT", root + "/providers/fixture"),
    ]
    assert seen[1][2] == {**ADD, "note": ""}
    assert seen[2][2] == change
    assert seen[4][2] == PROVIDER


async def test_key_text_and_bad_names_never_reach_broker(sqlite_db, monkeypatch):
    seen = []
    upstream(monkeypatch, lambda request: seen.append(request))
    async with client(console_app()) as owner:
        secret = {**PROVIDER, "api_key": "fixture-secret"}
        assert (await owner.post(BASE + "/providers/fixture", json=secret)
                ).status_code == 422
        assert (await owner.post(BASE + "/providers/Bad_Name", json=PROVIDER)
                ).status_code == 422
        half = {**ADD, "price": {"input_usd_per_mtok": 1}}
        assert (await owner.post(BASE, json=half)).status_code == 422
    assert not seen


@pytest.mark.parametrize(("status", "detail", "expected", "words"), [
    (409, "gemini/x is already in the list", 409, "уже есть в списке"),
    (409, "The model has not passed a probe yet", 409, "Проверить"),
    (422, "base_url must be the https address", 422, "https://"),
    (422, "something new", 422, "Проверьте поля"),
    (403, "scope", 403, "нет права"),
    (401, "bad key", 503, "недоступен"),
    (500, "internal-fixture-text", 503, "недоступен"),
])
async def test_refusals_are_said_in_words(
    sqlite_db, monkeypatch, status, detail, expected, words,
):
    upstream(monkeypatch, lambda _: httpx.Response(status, json={"detail": detail}))
    async with client(console_app()) as owner:
        reply = await owner.post(BASE, json=ADD)
    assert reply.status_code == expected
    assert words in reply.json()["detail"]
    assert detail not in reply.text


async def test_slow_probe_is_pending_and_outage_is_not(sqlite_db, monkeypatch):
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    upstream(monkeypatch, slow)
    probe = {"id": "gemini/fixture-model"}
    async with client(console_app()) as owner:
        assert (await owner.post(BASE, json=ADD)).json() == {"pending": True}
        assert (await owner.post(BASE + "/probe", json=probe)).json() == {
            "pending": True}
        assert (await owner.get(BASE)).status_code == 503

        def down(request):
            raise httpx.ConnectError("down", request=request)

        upstream(monkeypatch, down)
        assert (await owner.post(BASE + "/probe", json=probe)).status_code == 503


async def test_missing_management_key_is_explained(sqlite_db, monkeypatch):
    monkeypatch.delenv("BROKER_MANAGEMENT_KEY", raising=False)
    async with client(console_app()) as owner:
        reply = await owner.get(BASE)
    assert reply.status_code == 503
    assert "не подключено" in reply.json()["detail"]
