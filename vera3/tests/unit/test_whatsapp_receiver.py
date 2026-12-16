"""Independent receiver boundary. Everything here uses a fixture, never a real account."""
from __future__ import annotations

import base64
import json

import httpx
import pytest
from console_kit import BASE, client, console_app
from dashboard.console import whatsapp
from dashboard.console.inbox import feed, repo, sources, worker
from fastapi import HTTPException
from test_inbox_dispatch import add, event
from vera_shared.ingest.authorship import OWNER, resolve_author

pytestmark = pytest.mark.asyncio
PATH = "/console/api/connectors/whatsapp/"
ROOT = "/console/api/inbox/"
ID = "wa:" + "a" * 64
ACCOUNT = "wa:" + "b" * 24
IMAGE = {"size": 21, "pixels": base64.b64encode(bytes(441)).decode()}


def _stub(monkeypatch, handler):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    monkeypatch.setenv("WA_SOCKET", "/fixture/control.sock")

    def transport(*, uds):
        assert uds == "/fixture/control.sock"
        return httpx.MockTransport(handler)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)


async def test_private_explicit_qr(sqlite_db, monkeypatch):
    app = console_app()
    requests = []

    def receiver(request):
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"state": "pairing", "image": IMAGE, "remaining": 119,
                                         "account": "private-fixture", "earliest": "2020-01-03T00:00:00Z"})

    async with client(app, signed_in=False) as c:
        assert (await c.post(PATH+"start", json={"confirmed": True})).status_code == 401
    async with client(app) as c, client(app) as second:
        _stub(monkeypatch, receiver)
        for action in ("start", "poll", "cancel"):
            assert (await c.post(PATH+action, json={}, headers={"Origin": "https://example.org"})).status_code == 403
        assert (await c.post(PATH+"start", json={})).status_code == 400
        assert (await c.post(PATH+"start", json={"confirmed": 1})).status_code == 422
        assert (await c.post(PATH+"start", json={"confirmed": True, "session": "override"})).status_code == 422
        listing = await c.get("/console/api/connectors")
        assert "pixels" not in listing.text and "private-fixture" not in listing.text
        assert "2020-01-03" in listing.text and requests == [("/status", {})]
        result = await c.post(PATH+"start", json={"confirmed": True})
        assert result.json()["image"] == IMAGE and "no-store" in result.headers["cache-control"]
        assert "private-fixture" not in result.text and "session" not in result.text
        assert (await c.post(PATH+"poll", json={})).json()["remaining"] == 119
        assert "image" not in (await c.post(PATH+"cancel", json={})).json()
        await second.post(PATH+"poll", json={})
        assert requests[1][1] == requests[2][1] == requests[3][1] != requests[4][1]
        assert len(requests[1][1]["session"]) == 64
        assert await sources.whatsapp_signal() == ("pairing", 0, None)


async def test_unavailable_and_malformed(monkeypatch, sqlite_db):
    app = console_app()
    monkeypatch.delenv("WA_SOCKET", raising=False)
    with pytest.raises(HTTPException):
        await whatsapp.call("poll")
    async with client(app) as c:
        _stub(monkeypatch, lambda _: httpx.Response(404, json={"secret": "no"}))
        assert await whatsapp.summary() == {"state": "unknown", "server": True}
        assert (await sources.whatsapp_state())[0] is None
        assert (await c.post(PATH+"poll", json={})).status_code == 503
        for bad in ({"size": 10, "pixels": ""}, {"size": 21, "pixels": "abc="}, {}):
            def broken(_, bad=bad):
                return httpx.Response(200, json={"state": "pairing", "remaining": 10, "image": bad or {"x": 1}})

            _stub(monkeypatch, broken)
            assert (await c.post(PATH+"poll", json={})).status_code == 503
        _stub(monkeypatch, lambda _: httpx.Response(200, json={"state": "connected", "linked": True,
                                                                "latest": "2026-01-03T00:00:00Z", "image": IMAGE}))
        assert (await sources.whatsapp_state())[0] is True
        assert "image" not in (await c.post(PATH+"poll", json={})).json()


async def test_history_is_context_not_an_automatic_task(sqlite_db):
    own = {"direction": "sent", "from_me": True, "author_role": "self"}
    assert resolve_author("whatsapp", own) == OWNER
    await add(sqlite_db, event(1, source="whatsapp", meta={"history": True}),
              event(2, source="whatsapp", meta=own),
              event(3, source="whatsapp", meta={"history": False}),
              event(4, source="whatsapp", meta={"direction": "received"}))
    found = {m["id"]: m["decision"] for m in (await feed.inbox("", "", "", ""))["items"]}
    assert found["1"] == "memory" and "2" not in found
    cfg = await worker.configure(True)
    assert {r["id"] for r in await worker._candidates(cfg, set(), [])} == {3, 4}
    assert len(await repo.events(sources=("whatsapp",))) == 4


async def test_private_attachment_lookup(sqlite_db, monkeypatch):
    meta = {"media_meta": {"mime": "image/jpeg", "name": "test.jpg"}, "server_media": True}
    item = event(1, source="whatsapp", meta=meta, account=ACCOUNT)
    item.source_event_id = ID
    await add(sqlite_db, item, event(2, source="whatsapp", meta={**meta, "from_me": True}),
              event(3, source="whatsapp", meta=meta, account=ACCOUNT))
    calls = []
    photo = b"\xff\xd8\xffsynthetic"

    def receiver(request):
        calls.append(json.loads(request.content))
        assert request.url.path == "/media"
        return httpx.Response(200, content=photo, headers={"Content-Type": "application/octet-stream"})

    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(ROOT+"1/files/0")).status_code == 401
    async with client(app) as c:
        _stub(monkeypatch, receiver)
        info = await c.get(ROOT+"1/message")
        assert info.json()["attachments"][0]["image"] and ID not in info.text
        assert (await c.get(ROOT+"2/files/0")).status_code == 404
        assert (await c.get(ROOT+"1/files/1")).status_code == 404
        assert (await c.get(ROOT+"3/files/0")).status_code == 502
        assert calls == []
        r = await c.get(ROOT+"1/files/0")
        assert r.content == photo and "no-store" in r.headers["cache-control"]
        assert calls == [{"id": ID, "index": 0, "account": ACCOUNT}]
        with pytest.raises(ValueError):
            await whatsapp.download(ID, ACCOUNT, len(photo) - 1)
        for bad in (httpx.Response(404), httpx.Response(200, json={}),
                    httpx.Response(200, content=b"", headers={"Content-Type": "application/octet-stream"})):
            _stub(monkeypatch, lambda _, bad=bad: bad)
            assert (await c.get(ROOT+"1/files/0")).status_code == 502
        monkeypatch.delenv("WA_SOCKET")
        assert (await c.get(ROOT+"1/files/0")).status_code == 502
