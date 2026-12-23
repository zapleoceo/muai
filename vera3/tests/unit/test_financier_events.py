"""Financial handoffs without a posting, late receipts, scope and idempotency."""
import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from dashboard.console.financier import deps, deps_io, event_queue, event_review
from dashboard.console.financier.tools import Ctx
from dashboard.console.studio_team import repo
from financier_support import LEDGER_DDL, NOW, REFS, TODAY, ddl, sql
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_money import EventMoneyRow
from vera_shared.inbox.clarification import KIND as QUESTION

pytestmark = pytest.mark.asyncio
CTX = Ctx(REFS, TODAY)
ANSWER = ('{"decision":"include","reason":"Оплата проекта"}', {})


async def _seed(db, project="veranda", source="telegram", meta=None, tx_id=None):
    await ddl(db, LEDGER_DDL[:4])
    async with db() as s:
        s.add(EventRow(id=81, source=source, source_event_id="81", metadata_=meta, occurred_at=NOW,
                       project=project, content_text="secret message", triage_status="done"))
        await s.flush()
        s.add(EventMoneyRow(event_id=81, amount=Decimal(50), currency="USD", origin="text",
                            occurred_at=NOW, excerpt="secret receipt"))
        s.add(InboxItemRow(source_kind="event", source_ref="81", source=source, tx_id=tx_id, status="decided",
                           reaction="to_finance", kv_receipt={"project": project}, summary="secret summary"))
        await repo.upsert(s, "inbox_agent_rules", "finance", {"text": "role instruction"})
        await repo.upsert(s, "inbox_project_rules", "veranda", {"text": "project instruction"})


async def _body(db, kind=event_queue.KIND):
    async with db() as s:
        return await repo.get_body(s, kind, "81", lock=False)


async def test_event_without_tx_then_receipt(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db)
    ask = AsyncMock(return_value=ANSWER)
    assert await deps_io.inbox_count() == 1
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    assert await deps_io.inbox_count() == 0
    await sql(sqlite_db, "UPDATE inbox_items SET updated_at='2027-01-01 00:00:00'")
    assert await event_review.review_events(CTX, ask, 1) == (0, 0)
    messages = ask.await_args.args[0]
    assert all(label in messages[0]["content"] for label in ("role instruction", "project instruction"))
    assert "secret receipt" in str(messages)
    assert "secret message" not in str(messages) and "secret summary" not in str(messages)
    await sql(sqlite_db, "UPDATE event_money SET excerpt='edited'")
    assert await event_review.review_events(CTX, ask, 1) == (0, 0)  # the text of a receipt reopens nothing
    body = await _body(sqlite_db)
    assert (body["project"], body["source"], body["decision"], body["tx_id"]) == ("veranda", "telegram", "include", None)
    assert "Учесть" in (await event_queue.event_results([81]))[81]
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1,81,'receipt',1,'owner')")
    assert await event_queue.event_results([81]) == {}
    assert await event_review.review_events(CTX, ask, 1) == (0, 0)
    await sql(sqlite_db, "INSERT INTO fin_accounts VALUES (1,'Mine','USD','mono:k1')")
    await sql(sqlite_db, "INSERT INTO fin_transactions VALUES (1,1,'statement',:at,:day,50,'USD','shop',NULL)",
              {"at": NOW, "day": TODAY})
    ask.return_value = ('{"decision":"exclude","reason":"Дубликат"}', {})
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    assert await event_review.review_events(CTX, ask, 1) == (0, 0)
    assert ask.await_count == 2
    assert (await _body(sqlite_db))["tx_id"] == 1
    assert "Исключить" in (await event_queue.event_results([81]))[81]


async def test_unknown_project_single_question_then_requeue(sqlite_db):
    await _seed(sqlite_db, project="other")
    ask = AsyncMock(return_value=ANSWER)
    assert await event_review.review_events(CTX, ask, 3) == (1, 0)
    assert (await _body(sqlite_db))["decision"] == "clarify"
    assert (await _body(sqlite_db, QUESTION))["delivery"] == "manual"
    assert await event_review.review_events(CTX, ask, 3) == (0, 0)
    ask.assert_not_awaited()
    async with sqlite_db() as s:
        item = await s.get(InboxItemRow, 1)
        item.kv_receipt = {"project": "personal"}
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    assert (await _body(sqlite_db))["decision"] == "include"


@pytest.mark.parametrize(("source", "meta"), [
    ("gmail", {"to": "payments+1@example.invalid"}),
    ("telegram", {"sender_id": 5683180860, "direction": "received", "sender_username": "@AutoPay_Telebot"}),
])
async def test_project_connectors_do_not_reach_review(sqlite_db, monkeypatch, source, meta):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    await _seed(sqlite_db, project="personal", source=source, meta=meta)
    ask = AsyncMock()
    assert await event_review.review_events(CTX, ask, 2) == (0, 0)
    ask.assert_not_awaited()
    assert not await _body(sqlite_db)
    assert not await _body(sqlite_db, QUESTION)
    assert not await deps.money_near(Decimal(50), "USD", NOW)
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1,81,'receipt',1,'owner')")
    assert not await deps.linked_receipts(1)


async def test_invalid_reply_retry_and_changed_route(sqlite_db):
    await _seed(sqlite_db)
    ask = AsyncMock(return_value=(json.dumps({"decision": "done"}), {}))
    assert await event_review.review_events(CTX, ask, 2) == (0, 1)
    assert "decision" not in await _body(sqlite_db)

    async def reroute(_):
        await sql(sqlite_db, "UPDATE inbox_items SET reaction='no_action'")
        return ANSWER

    assert await event_review.review_events(CTX, reroute, 2) == (0, 0)
    assert "decision" not in await _body(sqlite_db)


async def test_card_counts_only_exact_visible_event_ids(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db)
    async with sqlite_db() as db:
        for ref in ("081", "81x", "text", "9223372036854775808", "1" * 40):
            db.add(InboxItemRow(source_kind="event", source_ref=ref, status="decided", reaction="to_finance"))
    assert await deps_io.inbox_count() == 1
    await sql(sqlite_db, "UPDATE events SET triage_status='hidden' WHERE id=81")
    assert await deps_io.inbox_count() == 0
