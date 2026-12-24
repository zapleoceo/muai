"""Reconnecting one mailbox for gmail.modify: the old token survives everything but a full success."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard import auth, source_actions
from dashboard import gmail_oauth_service as svc
from dashboard.app import app
from dashboard.console import connectors
from sqlalchemy import select
from vera_shared.crypto import decrypt, encrypt
from vera_shared.db.models_sources import GmailAccountRow

pytestmark = pytest.mark.asyncio
_REAL = httpx.AsyncClient
OWN, SECOND, WORK = "owner.one@example.test", "owner.two@example.test", "me@itstep.org"
SEEN = datetime(2026, 12, 24, 10)


@pytest_asyncio.fixture
async def boxes(sqlite_db):
    async with sqlite_db() as db:
        rows = [GmailAccountRow(email=email, refresh_token_enc=encrypt("old"), history_id="5",
                                last_polled_at=SEEN) for email in (OWN, SECOND, WORK)]
        db.add_all(rows)
        await db.flush()
        return [row.id for row in rows]


def google(email: str, scope: str, *, down: bool = False):
    def handler(request: httpx.Request) -> httpx.Response:
        if down:
            raise httpx.ConnectError("down")
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"refresh_token": "new", "access_token": "a", "scope": scope + " openid"})
        return httpx.Response(200, json={"email": email})
    return patch.object(svc.httpx, "AsyncClient",
                        lambda **kw: _REAL(transport=httpx.MockTransport(handler), **kw))


async def stored(sqlite_db, ident: int) -> tuple[str, GmailAccountRow]:
    async with sqlite_db() as db:
        row = await db.scalar(select(GmailAccountRow).where(GmailAccountRow.id == ident))
        return decrypt(row.refresh_token_enc), row


async def shown() -> dict[int, dict]:
    return {box["id"]: box for box in await connectors.list_gmail_mailboxes()}


async def test_success_swaps_the_token_and_keeps_the_cursor(sqlite_db, boxes):
    assert not (await shown())[boxes[0]]["can_mark"]
    with google(OWN.upper(), svc.MODIFY):
        assert (await svc.complete_gmail_oauth("c", boxes[0])).kind == "connected"
    token, row = await stored(sqlite_db, boxes[0])
    assert token == "new" and row.history_id == "5" and row.last_polled_at == SEEN
    seen = await shown()
    assert len(seen) == 3 and seen[boxes[0]]["can_mark"] and not seen[boxes[1]]["can_mark"]
    async with sqlite_db() as db:  # a token written past this flow has no known right
        (await db.get(GmailAccountRow, boxes[0])).refresh_token_enc = encrypt("other")
    assert not (await shown())[boxes[0]]["can_mark"]


@pytest.mark.parametrize(("email", "scope", "down", "kind"), [
    (SECOND, svc.MODIFY, False, "wrong_mailbox"),
    ("stranger@example.test", svc.MODIFY, False, "wrong_mailbox"),
    (OWN, svc.READONLY, False, "no_gmail_scope"),
    (OWN, svc.MODIFY, True, "google_unavailable"),
])
async def test_any_refusal_keeps_every_old_token(sqlite_db, boxes, email, scope, down, kind):
    with google(email, scope, down=down):
        assert (await svc.complete_gmail_oauth("c", boxes[0])).kind == kind
    assert [(await stored(sqlite_db, ident))[0] for ident in boxes] == ["old"] * 3
    assert len(await shown()) == 3


async def test_work_mailbox_stays_read_only(sqlite_db, boxes):
    work = boxes[2]
    row = (await shown())[work]
    assert row["work"] and not row["reconnect"]
    assert await svc.gmail_scope_for(work) == svc.READONLY
    assert await svc.gmail_scope_for(boxes[0]) == await svc.gmail_scope_for(0) == svc.MODIFY
    with google(WORK, svc.MODIFY):
        assert (await svc.complete_gmail_oauth("c")).kind == "work_mailbox"
    assert (await stored(sqlite_db, work))[0] == "old"
    async with sqlite_db() as db:
        (await db.get(GmailAccountRow, work)).needs_reauth = True
    assert (await shown())[work]["reconnect"]
    with google(WORK, svc.READONLY):
        assert (await svc.complete_gmail_oauth("c", work)).kind == "connected"
    token, saved = await stored(sqlite_db, work)
    assert token == "new" and not saved.needs_reauth and saved.last_polled_at is None
    assert not (await shown())[work]["can_mark"]


async def test_link_carries_the_mailbox_and_hides_the_address(sqlite_db, boxes, monkeypatch):
    monkeypatch.setattr(svc, "CLIENT_ID", "synthetic")
    monkeypatch.setattr(svc, "CLIENT_SECRET", "synthetic")
    async with _REAL(transport=httpx.ASGITransport(app=app), base_url="https://dashboard.invalid") as browser:
        assert (await browser.get(f"/api/gmail/start?mailbox={boxes[0]}")).status_code == 401
        browser.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
        start = (await browser.get(f"/api/gmail/start?mailbox={boxes[0]}")).headers["location"]
        assert auth.oauth_state_mailbox(httpx.URL(start).params["state"]) == boxes[0]
        assert (await browser.get("/api/gmail/start?mailbox=999")).status_code == 404
    pult = console_app()
    pult.include_router(source_actions.router)
    async with client(pult) as c:
        c.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
        listing = await c.get("/console/api/connectors")
        assert "ow…e@example.test" in listing.text and OWN not in listing.text
        link = await c.get(f"/sources/gmail/connect/{boxes[0]}")
        assert link.headers["location"] == f"/api/gmail/start?mailbox={boxes[0]}"
        assert (await c.get("/sources/gmail/connect/0")).status_code == 404
