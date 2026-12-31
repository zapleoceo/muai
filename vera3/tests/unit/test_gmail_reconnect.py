"""Reconnecting one mailbox for gmail.modify: the old token survives everything but a full success."""
from __future__ import annotations

import asyncio
from datetime import datetime
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard import auth, source_actions
from dashboard import gmail_oauth_service as svc
from dashboard import google_consent as consent
from dashboard.app import app
from dashboard.gmail_oauth_repo import list_gmail_mailboxes
from sqlalchemy import event, select
from vera_shared.crypto import decrypt, encrypt
from vera_shared.db.engine import get_engine
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.inbox import owner_actions

pytestmark = pytest.mark.asyncio
_REAL = httpx.AsyncClient
CALLBACK = "/api/gmail/oauth/callback"
OWN, SECOND, WORK = "owner.one@example.test", "owner.two@example.test", "me@itstep.org"
STRANGER = "stranger@example.test"
SEEN = datetime(2026, 12, 24, 10)


@pytest_asyncio.fixture
async def boxes(sqlite_db, monkeypatch):
    monkeypatch.setattr(consent, "CLIENT_ID", "synthetic")
    monkeypatch.setattr(consent, "CLIENT_SECRET", "synthetic")
    async with sqlite_db() as db:
        rows = [GmailAccountRow(email=email, refresh_token_enc=encrypt("old"), history_id="5",
                                last_polled_at=SEEN) for email in (OWN, SECOND, WORK)]
        db.add_all(rows)
        await db.flush()
        return [row.id for row in rows]


class Google:
    """Answers for one login. The code names the account: `<email>|<scope>`."""

    def __init__(self, monkeypatch):
        self.exchanges, self.body, self.gates = [], None, {}
        monkeypatch.setattr(svc.httpx, "AsyncClient",
                            lambda **kw: _REAL(transport=httpx.MockTransport(self.answer), **kw))

    async def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            self.exchanges.append(form)
            if self.body is not None:
                return httpx.Response(200, text=self.body)
            email, scope = form["code"][0].split("|")
            if gate := self.gates.get(email):
                gate[0].set()
                await gate[1].wait()
            return httpx.Response(200, json={"refresh_token": "new-" + email, "access_token": email,
                                             "scope": scope + " openid"})
        email = request.headers["authorization"].removeprefix("Bearer ")
        return httpx.Response(200, json={"email": email, "email_verified": True})


@pytest.fixture
def google(monkeypatch):
    return Google(monkeypatch)


def browser(session: bool = True) -> httpx.AsyncClient:
    result = _REAL(transport=httpx.ASGITransport(app=app), base_url="https://dashboard.invalid")
    if session:
        result.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
    return result


async def start(tab, mailbox: int = 0):
    answer = await tab.get("/api/gmail/start", params={"mailbox": mailbox})
    assert answer.status_code == 307 and "HttpOnly" in answer.headers["set-cookie"]
    return httpx.URL(answer.headers["location"]).params


async def finish(tab, state: str, email: str, scope: str = svc.MODIFY):
    return await tab.get(CALLBACK, params={"state": state, "code": f"{email}|{scope}"})


async def tokens(sqlite_db) -> dict[str, str]:
    async with sqlite_db() as db:
        return {row.email: decrypt(row.refresh_token_enc) for row in await db.scalars(select(GmailAccountRow))}


UNCHANGED = {OWN: "old", SECOND: "old", WORK: "old"}


async def shown() -> dict[int, dict]:
    return {box["id"]: box for box in await list_gmail_mailboxes()}


async def test_mailboxes_take_two_sessions_whatever_their_number(sqlite_db, boxes):
    opened = []
    engine = get_engine().sync_engine
    event.listen(engine, "checkout", lambda *_: opened.append(1))
    found = await shown()
    assert len(opened) == 2
    assert [found[box]["work"] for box in boxes] == [False, False, True]


async def test_success_swaps_one_token_and_keeps_the_cursor(sqlite_db, boxes, google):
    async with browser() as tab:
        asked = await start(tab, boxes[0])
        assert set(asked["scope"].split()) == {
            svc.MODIFY, "https://www.googleapis.com/auth/userinfo.email", "openid"}
        assert asked["include_granted_scopes"] == "false" and asked["access_type"] == "offline"
        page = await finish(tab, asked["state"], OWN)
    assert page.status_code == 200 and OWN in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    assert consent.challenge(google.exchanges[0]["code_verifier"][0]) == asked["code_challenge"]
    assert await tokens(sqlite_db) == {**UNCHANGED, OWN: "new-" + OWN}
    async with sqlite_db() as db:
        row = await db.get(GmailAccountRow, boxes[0])
        assert row.history_id == "5" and row.last_polled_at == SEEN
    [made] = await owner_actions.recent()
    assert (made.account, made.action, made.params) == (OWN, "app_access_granted", {"scope": "gmail"})
    seen = await shown()
    assert seen[boxes[0]]["can_mark"] and not seen[boxes[1]]["can_mark"]
    async with sqlite_db() as db:  # a token written past this flow has no known right
        (await db.get(GmailAccountRow, boxes[0])).refresh_token_enc = encrypt("other")
    assert not (await shown())[boxes[0]]["can_mark"]


@pytest.mark.parametrize("mailbox", [True, False])
async def test_callback_needs_the_session_and_browser_that_started(sqlite_db, boxes, google, mailbox):
    async with browser() as tab, browser() as other, browser(session=False) as nobody:
        state = (await start(tab, boxes[0] if mailbox else 0))["state"]
        assert (await finish(nobody, state, STRANGER)).status_code == 401
        nobody.cookies.update({k: v for k, v in tab.cookies.items() if k != auth.COOKIE_NAME})
        assert (await finish(nobody, state, STRANGER)).status_code == 401
        assert (await finish(other, state, STRANGER)).status_code == 403
        assert not google.exchanges and await tokens(sqlite_db) == UNCHANGED
        assert (await finish(tab, state, OWN)).status_code == 200  # nobody else could spend the state


async def test_state_works_once(sqlite_db, boxes, google):
    async with browser() as tab:
        for first in ({"error": "access_denied"}, {"code": f"{SECOND}|{svc.MODIFY}"}, {"code": f"{OWN}|{svc.MODIFY}"}):
            state = (await start(tab, boxes[0]))["state"]
            kept = httpx.Cookies(tab.cookies)
            await tab.get(CALLBACK, params={"state": state, **first})
            before = await tokens(sqlite_db)
            tab.cookies = kept  # the copy an attacker would replay
            spent = len(google.exchanges)
            assert (await finish(tab, state, OWN)).status_code == 403
            assert len(google.exchanges) == spent and await tokens(sqlite_db) == before


async def test_two_logins_in_parallel_save_one(sqlite_db, boxes, google):
    async with browser() as one, browser() as two:
        first, second = [(await start(tab, box))["state"] for tab, box in ((one, boxes[0]), (two, boxes[1]))]
        assert (await finish(one, first, OWN)).status_code == 200
        assert (await finish(two, second, SECOND)).status_code == 403
        # The slower login is already at Google when a later one completes.
        arrived, release = google.gates[OWN] = (asyncio.Event(), asyncio.Event())
        slow = asyncio.create_task(finish(one, (await start(one, boxes[0]))["state"], OWN))
        await asyncio.wait_for(arrived.wait(), 5)
        async with sqlite_db() as db:
            (await db.get(GmailAccountRow, boxes[0])).refresh_token_enc = encrypt("kept")
        assert (await finish(two, (await start(two, boxes[1]))["state"], SECOND)).status_code == 200
        release.set()
        assert (await slow).status_code == 403
    assert await tokens(sqlite_db) == {OWN: "kept", SECOND: "new-" + SECOND, WORK: "old"}


@pytest.mark.parametrize(("email", "scope", "needle"), [
    (SECOND, svc.MODIFY, "Нужен ящик"),
    (STRANGER, svc.MODIFY, "Нужен ящик"),
    (WORK, svc.MODIFY, "Нужен ящик"),
    (OWN, svc.READONLY, "Не выдан доступ"),
])
async def test_refusal_keeps_every_token(sqlite_db, boxes, google, email, scope, needle):
    async with browser() as tab:
        page = await finish(tab, (await start(tab, boxes[0]))["state"], email, scope)
        assert page.status_code == 400 and needle in page.text and "Доступ не изменён" in page.text
        denied = await tab.get(CALLBACK, params={"state": (await start(tab, boxes[0]))["state"],
                                                 "error": "access_denied"})
    assert denied.status_code == 400 and "Доступ не изменён" in denied.text
    assert not await owner_actions.recent()
    assert await tokens(sqlite_db) == UNCHANGED


@pytest.mark.parametrize("body", ["<html>oops</html>", "[]", '{"scope": 5}'])
async def test_unreadable_google_answer_has_a_page(sqlite_db, boxes, google, body):
    google.body = body
    async with browser() as tab:
        page = await finish(tab, (await start(tab, boxes[0]))["state"], OWN)
    assert page.status_code == 502 and "Google не ответил" in page.text
    assert await tokens(sqlite_db) == UNCHANGED


async def test_work_mailbox_never_gets_modify(sqlite_db, boxes, google):
    work = boxes[2]
    row = (await shown())[work]
    assert row["work"] and not row["reconnect"]
    async with browser() as tab:
        for mailbox in (0, work):  # «Добавить ящик» and its own row, with more than was asked
            page = await finish(tab, (await start(tab, mailbox))["state"], WORK)
            assert page.status_code == 400 and "рабочий ящик" in page.text
        assert await tokens(sqlite_db) == UNCHANGED
        async with sqlite_db() as db:
            (await db.get(GmailAccountRow, work)).needs_reauth = True
        assert (await shown())[work]["reconnect"]
        asked = await start(tab, work)
        assert svc.READONLY in asked["scope"].split() and svc.MODIFY not in asked["scope"]
        assert (await finish(tab, asked["state"], WORK, svc.READONLY)).status_code == 200
    assert (await tokens(sqlite_db))[WORK] == "new-" + WORK
    async with sqlite_db() as db:
        saved = await db.get(GmailAccountRow, work)
        assert not saved.needs_reauth and saved.last_polled_at is None
    assert not (await shown())[work]["can_mark"]


async def test_links_and_listing(sqlite_db, boxes):
    async with browser(session=False) as nobody, browser() as tab:
        assert (await nobody.get("/api/gmail/start")).status_code == 401
        assert (await tab.get("/api/gmail/start?mailbox=999")).status_code == 404
    pult = console_app()
    pult.include_router(source_actions.router)
    async with client(pult) as c:
        c.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
        listing = await c.get("/console/api/connectors")
        assert OWN in listing.text
        link = await c.get(f"/sources/gmail/connect/{boxes[0]}")
        assert link.headers["location"] == f"/api/gmail/start?mailbox={boxes[0]}"
        assert (await c.get("/sources/gmail/connect/0")).status_code == 404
