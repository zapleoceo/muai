"""Exact owner-only CI readback: no mail fetch, no binding or mark-read side effect."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from console_kit import client, console_app
from office_mail_fake import MAILBOX, REPO, SHA, mail_meta, run_body
from sqlalchemy import select
from test_inbox_dispatch import add, event
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.office.mail_intake import ci_github, ci_mark_proof
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ROOT = "/console/api/inbox/"
KEY = f"ci:{REPO}:11:1:{SHA}"
LEGACY = KEY.rsplit(":", 1)[0]


@pytest.fixture(autouse=True)
def read_only(monkeypatch):
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    monkeypatch.setenv("OFFICE_MAIL_REPOS", REPO)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **kw: pytest.fail("No external requests"))


def path(ident: int) -> str:
    return f"{ROOT}{ident}/message"


def mail(ident: int, **kw):
    meta, _ = mail_meta(11)
    return event(ident, source="gmail", meta=kw.pop("meta", meta), account=kw.pop("account", MAILBOX),
                 at=utc_naive_now() - timedelta(days=30), **kw)


def receipt(ident: int, key: str | None):
    body = {"decision": "memory", "reason": "private-raw-reason", "source": "private-mail"}
    if key:
        body.update(ci_key=key, ci_decision="ignored", ci_reason="superseded_by_green", task_ids=["fix"])
    return ConsoleStudioItemRow(kind="inbox_receipt", id=str(ident), body=body)


def signal(key: str):
    source = ci_github._facts(REPO, run_body(11))
    green = ci_github._facts(REPO, run_body(12, "success"))
    proof = ci_mark_proof.for_run(source, green, "superseded_by_green")
    assert proof
    return OfficeMailItemRow(key=key, kind="ci", decision="ignored", reason="superseded_by_green",
                             task_ids=["fix"], data={**proof, "secret": "private-mail-content"})


def audit(ident: int, result: str):
    return McpAuditRow(client="internal/inbox", tool="mark_read", target_kind="gmail_mark_read",
                       target_id=ident, args={"result": result, "tries": 2, "message_id": "private-mail-id"})


async def test_old_exact_receipt_and_callback_are_read_without_message(sqlite_db):
    original = receipt(1, KEY)
    await add(sqlite_db, mail(1), original, signal(KEY),
              InboxItemRow(source_kind="event", source_ref="1", kv_receipt=original.body),
              audit(1, "marked"), audit(1, "private-unknown-result"), audit(2, "already_read"))
    async with client(console_app()) as c:
        result = await c.get(path(1), params={"ci_proof": True, "expected_ci_key": KEY})
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        body = result.json()
        assert body["event_id"] == 1 and body["receipt_exists"] is True and body["display_ci_key"] == KEY
        assert body["receipt"]["ci_key"] == KEY and body["receipt"]["tasks"] == ["fix"]
        current, legacy = body["journal"]
        assert current["key"] == KEY and current["bound_to_event"] and current["displayed_for_event"]
        assert current["found"] and current["proof_valid"] and current["entry"]["proof"]["green_run"] == 12
        assert current["entry"]["tasks"] == ["fix"] and not current["entry"]["callbacks"]
        assert legacy["key"] == LEGACY and not legacy["found"] and not legacy["bound_to_event"]
        assert body["callbacks"] == [{"result": "marked", "tries": 2}, {"result": "not_confirmed", "tries": 2}]
        assert "private-" not in result.text and MAILBOX not in result.text and "sender" not in body
    async with sqlite_db() as db:
        saved = await db.scalar(select(ConsoleStudioItemRow).where(ConsoleStudioItemRow.id == "1"))
        assert saved.body == original.body
        assert len(list(await db.scalars(select(McpAuditRow)))) == 3
        assert len(list(await db.scalars(select(OfficeMailItemRow)))) == 1


async def test_expected_key_is_not_a_binding_for_legacy_no_action(sqlite_db):
    await add(sqlite_db, mail(1), receipt(1, None), signal(KEY), audit(2, "marked"))
    async with client(console_app()) as c:
        data = (await c.get(path(1), params={"ci_proof": True, "expected_ci_key": KEY})).json()
        assert data["receipt"] == {"ci_key": None, "decision": "memory", "ci_reason": None,
                                   "ci_decision": None, "tasks": []}
        assert data["callbacks"] == []
        assert data["journal"][0]["found"] and not data["journal"][0]["bound_to_event"]
        assert data["journal"][0]["proof_valid"]
        assert not data["journal"][1]["found"]
        absent_key = f"ci:{REPO}:99:1:{SHA}"
        absent = (await c.get(path(1), params={"ci_proof": True, "expected_ci_key": absent_key})).json()
        assert all(not item["found"] and not item["proof_valid"] for item in absent["journal"])


async def test_proof_mode_keeps_existing_owner_and_source_scope(sqlite_db):
    await add(sqlite_db, mail(1), mail(2, account="other@itstep.org"), mail(3, account="unknown@example.invalid"),
              mail(4, status="hidden"), mail(5, meta={"subject": "private-ordinary-mail"}),
              event(6), mail(7, meta={**mail_meta(11)[0], "direction": "sent"}))
    app = console_app()
    params = {"ci_proof": True, "expected_ci_key": KEY}
    async with client(app, signed_in=False) as c:
        assert (await c.get(path(1), params=params)).status_code == 401
    async with client(app) as c:
        assert (await c.get(path(1), params=params, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        for ident in (0, 2, 3, 4, 5, 6, 7, 99):
            assert (await c.get(path(ident), params=params)).status_code == 404
        for key in (LEGACY, "invalid", f"ci:another/repo:11:1:{SHA}"):
            assert (await c.get(path(1), params={**params, "expected_ci_key": key})).status_code == 422
        assert (await c.get(path(1), params={"expected_ci_key": KEY})).status_code == 422
