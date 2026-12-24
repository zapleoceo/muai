"""The whole path of a CI letter: mail intake, card, dashboard and Gmail doubles wired together."""
from __future__ import annotations

import httpx
from ci_mail_kit import HELD, PAYLOAD, RUN
from dashboard import watchdog_loop
from dashboard.console.inbox import mark_read as caller
from dashboard.console.inbox.mark_read_later import ask_later
from gmail_mark_read_kit import Gmail, wire
from office_mail_fake import MAILBOX, PR_URL, FakeGithub, run_body
from test_inbox_recovery import configure
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.office.mail_intake import ci_service
from vera_shared.room.task_open import open_task


async def world(monkeypatch, mode, *, google=None, run=None):
    google = google or Gmail(labels=("INBOX", "UNREAD"), payload=PAYLOAD)
    transport = await wire(monkeypatch, google, mode)
    async with get_session() as db:
        db.add(GmailAccountRow(email=MAILBOX, refresh_token_enc=encrypt("synthetic-refresh")))
    calls = []

    def client():
        calls.append(1)
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(caller, "_client", client)
    github = FakeGithub()
    github.runs[RUN] = run or run_body(RUN)

    async def intake(**kwargs):
        return await ci_service.run_once(github.transport(), **kwargs)

    async def later():
        await ask_later(github.transport())

    monkeypatch.setattr(watchdog_loop, "mail_intake_once", intake)
    monkeypatch.setattr(watchdog_loop, "ask_later", later)
    await configure()
    await watchdog_loop.mail_intake_pass()  # the first pass only puts the cursor
    return google, github, calls


async def settle():
    await watchdog_loop.mail_intake_pass()
    for task in list(caller._running):
        await task


async def pr_card(held=True):
    """The card of the pull request the run belongs to."""
    await open_task(room="main", task_id="active-pr", agent="author", title="Fix", paths=None,
                    refs=[{"kind": "url", "ref": PR_URL}])
    if held:
        await change(RoomTaskRow, ("main", "active-pr"), **HELD)


async def change(model, key, **values):
    async with get_session() as db:
        row = await db.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)
