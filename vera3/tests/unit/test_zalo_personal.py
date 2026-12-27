"""Личный Zalo в пульте на заглушке приёмника: без сети, без аккаунта, без настоящего QR."""
from __future__ import annotations

import base64
import json

import httpx
import pytest
from console_kit import BASE, client, console_app
from dashboard.console import zalo_personal
from fastapi import HTTPException
from test_inbox_dispatch import add, event
from vera_shared.events.neighbours import chat_scope
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import read_policy as policy
from vera_shared.ingest.authorship import OWNER, resolve_author

pytestmark = pytest.mark.asyncio
LIST = "/console/api/connectors"
PATH = LIST + "/zalo/personal/"
QR = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
YES = {"confirmed": True}


def _stub(monkeypatch, handler):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    monkeypatch.setenv("ZALO_SOCKET", "/fixture/zalo.sock")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, uds: httpx.MockTransport(handler))


async def _row(c):
    return {r["key"]: r for r in (await c.get(LIST)).json()}.get("zalo_personal")


async def test_owner_only_and_the_code_stays_in_the_form(sqlite_db, monkeypatch):
    app, seen = console_app(), []

    def receiver(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"state": "pairing", "pairing": True, "remaining": 119, "image": QR,
                                         "secret": "fixture-secret"})

    _stub(monkeypatch, receiver)
    async with client(app, signed_in=False) as c:
        assert (await c.post(PATH + "start", json=YES)).status_code == 401
    async with client(app) as c, client(app) as second:
        assert (await c.post(PATH + "start", json=YES, headers={"Origin": "https://example.org"})).status_code == 403
        assert (await c.post(PATH + "start", json={})).status_code == 400
        assert (await c.post(PATH + "revoke", json={})).status_code == 400
        assert (await c.post(PATH + "send", json=YES)).status_code == 422
        assert (await c.post(PATH + "start", json={**YES, "session": "x"})).status_code == 422
        assert seen == []
        row = await _row(c)
        assert row["state"] == "new" and QR not in str(row) and seen == [("/status", {})]
        shown = await c.post(PATH + "start", json=YES)
        assert shown.json()["image"] == QR and "no-store" in shown.headers["cache-control"]
        assert "fixture-secret" not in shown.text
        await second.post(PATH + "poll", json={})
        assert seen[1][1]["session"] != seen[2][1]["session"] and len(seen[1][1]["session"]) == 64


async def test_states_disconnect_and_failures(sqlite_db, monkeypatch):
    answer = {"state": "connected", "linked": True, "pending": 1, "delivered": 5, "latest": "2026-12-01T00:00:00Z"}
    _stub(monkeypatch, lambda _: httpx.Response(200, json=answer))
    async with client(console_app()) as c:
        row = await _row(c)
        assert (row["state"], row["delivered"], row["title"]) == ("connected", 5, "Личный Zalo")
        assert (await c.post(PATH + "revoke", json=YES)).status_code == 503, "still linked is not a success"
        answer = {"state": "new", "linked": False, "check_phone": True}
        done = (await c.post(PATH + "revoke", json=YES)).json()
        assert done["check_phone"] and not done["linked"]
        for bad in ("<svg>", base64.b64encode(b"GIF89a").decode(), 5):
            answer = {"state": "pairing", "remaining": 5, "image": bad}
            assert (await c.post(PATH + "poll", json={})).status_code == 503
        answer = {"state": "surprise"}
        assert (await _row(c))["state"] == "unknown"
        monkeypatch.delenv("ZALO_SOCKET")
        assert await _row(c) is None
        with pytest.raises(HTTPException):
            await zalo_personal.call("status")


async def test_authors_chats_and_history(sqlite_db):
    assert resolve_author("zalo", {"sender_id": "202", "author_role": "counterparty"}) == ("zalo", "user:202")
    assert resolve_author("zalo", {"author_role": "self", "sender_id": "1"}) is OWNER
    assert resolve_author("zalo", {}) is None
    assert chat_scope("zalo", {"chat_id": "202"}) and chat_scope("zalo", {}) is None
    await add(sqlite_db, event(1, source="zalo", meta={"chat_id": "202"}),
              event(2, source="zalo", meta={"chat_id": "202", "history": True}))
    assert {row["id"] for row in await repo.events(sources=("zalo",))} == {1, 2}
    assert {row["id"] for row in await repo.events(sources=("zalo",), dispatch=True)} == {1}
    old = {"source": "zalo", "meta": {"history": True}, "project": None, "account": None, "content": "", "triage": {}}
    assert policy.skip_outcome(old, set()) == ("memory", "История Zalo · без автоматического поручения")
    assert not policy.visible({**old, "meta": {"author_role": "self"}})
