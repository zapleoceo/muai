"""Independent receiver boundary. Everything here uses a fixture, never a real account."""
from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from console_kit import BASE, client, console_app
from dashboard.console import whatsapp
from dashboard.console.inbox import catchup, feed, sources
from fastapi import HTTPException
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure
from vera_shared.inbox import event_repo as repo
from vera_shared.ingest.authorship import OWNER, resolve_author
from vera_shared.timeutil import utc_naive_now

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


async def test_history_is_context_not_an_automatic_task(sqlite_db, monkeypatch):
    await configure()
    now = utc_naive_now()
    own = {"direction": "sent", "from_me": True, "author_role": "self"}
    assert resolve_author("whatsapp", own) == OWNER
    await add(sqlite_db, event(1, source="whatsapp", received_at=now, meta={"history": True}),
              event(2, source="whatsapp", received_at=now, meta=own),
              event(3, source="whatsapp", received_at=now, meta={"history": False}),
              event(4, source="whatsapp", received_at=now, meta={"direction": "received"}))
    found = {m["id"]: m["decision"] for m in (await feed.inbox("", "", "", ""))["items"]}
    assert found["1"] == "memory" and "2" not in found
    # The queue itself is PostgreSQL only (test_inbox_server_pg); here is the choice of its inputs.
    queued = AsyncMock(return_value=0)
    monkeypatch.setattr(catchup, "_enqueue", queued)
    await catchup.recover_missing_jobs()
    assert set(queued.await_args.args[0]) == {3, 4}
    assert len(await repo.events(sources=("whatsapp",))) == 4


async def test_named_accounts_filter_and_revoke(sqlite_db, monkeypatch):
    slot, rev = "c" * 16, "d" * 24
    name = "Второй"
    auth = {"id": slot, "revision": rev, "confirmed": True}
    accounts = [{"id": "primary", "name": "Основной", "state": "connected", "linked": True},
                {"id": slot, "name": name, "state": "connected", "linked": True, "image": IMAGE,
                 "revision": rev, "account": ACCOUNT, "session": "private-fixture"}]
    calls = []

    def receiver(request):
        calls.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/status":
            return httpx.Response(200, json={"state": "connected", "accounts": accounts})
        return httpx.Response(200, json={"state": "new", "check_phone": True, "image": IMAGE})

    meta = {"whatsapp_slot": slot, "whatsapp_label": name, "history": True}
    await add(sqlite_db, event(1, source="whatsapp"),
              event(2, source="whatsapp", account=ACCOUNT, meta=meta),
              event(3, source="whatsapp", meta={"whatsapp_slot": "primary"}))
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.post(PATH+"revoke", json=auth)).status_code == 401
    async with client(app) as c:
        _stub(monkeypatch, receiver)
        listing = await c.get("/console/api/connectors")
        assert all(text not in listing.text for text in (ACCOUNT, "pixels", "private-fixture"))
        wa = next(s for s in listing.json() if s["key"] == "whatsapp")
        assert wa["accounts"][1]["revision"] == rev
        assert (await c.post(PATH+"revoke", json=auth, headers={"Origin": "https://example.org"})).status_code == 403
        for bad in ({"confirmed": True}, {**auth, "confirmed": False}, {"id": slot, "confirmed": True}):
            assert (await c.post(PATH+"revoke", json=bad)).status_code == 400
        assert (await c.post(PATH+"start", json={"name": name, "confirmed": True})).status_code == 400
        assert (await c.post(PATH+"start", json={"id": "../", "confirmed": True})).status_code == 422
        assert (await c.post(PATH+"start", json={"id": slot, "name": name, "confirmed": True})).status_code == 200
        assert calls[-1][1]["name"] == name and calls[-1][1]["id"] == slot
        response = await c.post(PATH+"revoke", json=auth)
        assert response.json()["check_phone"] and "pixels" not in response.text
        assert calls[-1][0] == "/disconnect" and calls[-1][1]["revision"] == rev and calls[-1][1]["id"] == slot
        path = ROOT.rstrip("/")
        assert (await c.get(path+"?wa=primary")).status_code == 422
        assert (await c.get(path+"?source=whatsapp&wa=bad")).status_code == 422
        primary = (await c.get(path+"?source=whatsapp&wa=primary")).json()["items"]
        assert {row["id"] for row in primary} == {"1", "3"}
        assert all(row["account_label"] == "Основной" for row in primary)
        feed_response = await c.get(path+"?source=whatsapp&decision=history&wa="+slot)
        assert ACCOUNT not in feed_response.text and rev not in feed_response.text
        page = feed_response.json()
        assert [(r["id"], r["account_label"]) for r in page["items"]] == [("2", name)]
        assert next(s for s in page["sources"] if s["id"] == "whatsapp")["accounts"][1] == {"id": slot, "name": name}
        assert (await c.get(ROOT+"2/message")).json()["source"].endswith(name)


async def test_private_attachment_lookup(sqlite_db, monkeypatch):
    meta = {"media_meta": {"mime": "image/jpeg", "name": "test.jpg"}, "server_media": True}
    item = event(1, source="whatsapp", meta=meta, account=ACCOUNT)
    item.source_event_id = ID
    await add(sqlite_db, item, event(2, source="whatsapp", meta={**meta, "from_me": True}),
              event(3, source="whatsapp", meta=meta, account=ACCOUNT))
    calls = []
    photo = b"\xff\xd8\xffsynthetic"

    def receiver(request):
        if request.url.path == "/status":  # no account list: keep trying the file
            return httpx.Response(200, json={"state": "connected"})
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


async def test_revoked_account_keeps_history_but_not_files(sqlite_db, monkeypatch):
    """After revocation the receiver forgets media keys: text stays, the file is unavailable."""
    slot = "e" * 16
    meta = {"media_meta": {"mime": "image/jpeg", "name": "test.jpg"}, "server_media": True,
            "whatsapp_slot": slot, "whatsapp_label": "Второй", "history": True}
    old = event(1, source="whatsapp", meta=meta, account=ACCOUNT)
    old.source_event_id = ID
    await add(sqlite_db, old, event(2, source="whatsapp", meta={"whatsapp_slot": "primary"}))
    revoked, media_calls = [], []

    def receiver(request):
        if request.url.path == "/status":
            return httpx.Response(200, json={"state": "connected", "accounts": [
                {"id": "primary", "name": "Основной", "state": "connected", "linked": True},
                {"id": slot, "name": "Второй", "state": "new" if revoked else "connected",
                 "linked": not revoked}]})
        assert request.url.path == "/media"
        media_calls.append(1)
        return httpx.Response(200, content=b"\xff\xd8\xffsynthetic", headers={"Content-Type": "application/octet-stream"})

    async with client(console_app()) as c:
        _stub(monkeypatch, receiver)
        assert (await c.get(ROOT+"1/files/0")).status_code == 200
        revoked.append(True)
        before = len(media_calls)
        page = (await c.get(ROOT.rstrip("/")+"?source=whatsapp&decision=history&wa="+slot)).json()
        assert [r["id"] for r in page["items"]] == ["1"]
        info = (await c.get(ROOT+"1/message")).json()
        assert info["text"] == "private 1" and info["source"].endswith("Второй") and not info["problem"]
        assert info["attachments"][0]["problem"] == whatsapp.REVOKED
        gone = await c.get(ROOT+"1/files/0")
        assert gone.status_code == 410 and gone.json() == {"detail": whatsapp.REVOKED}
        assert len(media_calls) == before  # the receiver is not even asked
        # If the status is unknown, the receiver's own 410 gives the same answer.
        revoked.clear()
        _stub(monkeypatch, lambda r: httpx.Response(410) if r.url.path == "/media" else httpx.Response(404))
        again = await c.get(ROOT+"1/files/0")
        assert again.status_code == 410 and again.json() == {"detail": whatsapp.REVOKED}
        # The first account is untouched and its history stays readable.
        assert (await c.get(ROOT+"2/message")).json()["text"] == "private 2"
