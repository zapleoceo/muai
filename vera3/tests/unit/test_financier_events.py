"""Financial handoffs without a posting, scope and idempotency. The code decides or hands over to the engine role;

what the model answers is in `test_financier_engine.py`."""
from datetime import timedelta
from decimal import Decimal

import pytest
from dashboard.console.department import roles, store
from dashboard.console.financier import (
    deps,
    deps_io,
    engine_role,
    event_queue,
    event_review,
)
from dashboard.console.financier.gate import EVENT, Engine
from dashboard.console.financier.tools import Ctx
from dashboard.console.inbox import clarifications
from dashboard.console.studio_team import repo
from financier_support import LEDGER_DDL, NOW, REFS, TODAY, create_tables, ddl, sql
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_money import EventMoneyRow
from vera_shared.inbox.clarification import KIND as QUESTION

pytestmark = pytest.mark.asyncio
CTX = Ctx(REFS, TODAY)


@pytest.fixture
def role(monkeypatch):
    """The engine role is registered, the engine itself does not run: handed over events stay queued."""
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)


async def _review(limit=1):
    waiting = set()
    return await event_review.review_events(CTX, Engine(), limit, waiting), waiting


async def _handed():
    return [(row["kind"], row["state"], row["data"]["payload"]) for row in await store.rows()]


async def _seed(db, project="veranda", source="telegram", meta=None, tx_id=None):
    await ddl(db, LEDGER_DDL[:4])
    await create_tables()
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


async def test_event_without_tx_goes_to_the_role_once(sqlite_db, monkeypatch, role):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db)
    assert await deps_io.inbox_count() == 1
    assert await _review() == ((0, 0), {81})
    assert await _handed() == [(EVENT, "queued", {"event_id": 81, "backlog": False})]
    assert await _review() == ((0, 0), {81})  # тот же вход: событие движка одно
    assert len(await _handed()) == 1 and not await _body(sqlite_db)
    assert await deps_io.inbox_count() == 1  # решения ещё нет
    now = await event_review.handover(81)
    messages = await event_review.question(now.row, now.policy, CTX)
    assert all(label in messages[0]["content"] for label in ("role instruction", "project instruction"))
    assert "secret message" not in str(messages) and "secret summary" not in str(messages)
    await sql(sqlite_db, "UPDATE event_money SET amount=70")  # вход изменился: его берёт новое событие
    assert await _review() == ((0, 0), {81})
    assert len(await _handed()) == 2


async def test_unknown_project_single_question_then_requeue(sqlite_db, role):
    await _seed(sqlite_db, project="other")
    assert await _review(3) == ((1, 0), set())
    assert (await _body(sqlite_db))["decision"] == "clarify"
    assert (await _body(sqlite_db, QUESTION))["delivery"] == "manual"
    assert await _review(3) == ((0, 0), set())
    assert await _handed() == []  # модель не нужна
    async with sqlite_db() as s:
        item = await s.get(InboxItemRow, 1)
        item.kv_receipt = {"project": "personal"}
    assert await _review() == ((0, 0), {81})
    assert len(await _handed()) == 1 and (await _body(sqlite_db))["decision"] == "clarify"  # прежнее, пока нет ответа


@pytest.mark.parametrize(("case", "expected", "reason"), [
    ("open", "waiting_owner", None), ("answered", "done", None), ("resolved", "done", None),
    ("answered_waiting_false", "done", None), ("resolved_waiting_false", "done", None),
    ("answered_changed_waiting_false", "left", "changed"), ("resolved_changed_waiting_false", "left", "changed"),
    ("waiting_false", "left", "question_mismatch"),
    ("other_question", "left", "question_mismatch"), ("other_room", "left", "question_mismatch"),
    ("outgoing", "left", "question_unavailable"), ("other_source", "left", "question_unavailable"),
    ("changed_review", "left", "changed"), ("stale_open", "left", "changed"),
])
async def test_progress_uses_the_owners_actual_question(sqlite_db, case: str, expected: str, reason: str | None):
    source = "unlisted" if case == "other_source" else "telegram"
    meta = {"direction": "outgoing"} if case == "outgoing" else None
    await _seed(sqlite_db, project="other", source=source, meta=meta)
    assert await _review() == ((1, 0), set())
    assert await store.rows() == []
    if case in ("answered", "answered_waiting_false", "answered_changed_waiting_false", "changed_review"):
        assert (await clarifications.answer(81, {"answer": "Ответ по этому событию"}))["accepted"]
    answered_revision = None
    if case in ("answered_waiting_false", "answered_changed_waiting_false"):
        answered_revision = (await event_review.handover(81)).row["revision"]
    if case in ("changed_review", "stale_open", "answered_changed_waiting_false", "resolved_changed_waiting_false"):
        await sql(sqlite_db, "UPDATE inbox_items SET tx_id=44 WHERE source_ref='81'")
    question_changes = {"stale_open": {"question": "Уточнение владельца"},
                        "resolved": {"status": "resolved"}, "resolved_waiting_false": {"status": "resolved"},
                        "resolved_changed_waiting_false": {"status": "resolved"},
                        "other_question": {"question": "Другой вопрос"}, "other_room": {"room": "other-room"}}
    review_changes = {"waiting_false": {"waiting": False},
                      "answered_waiting_false": {"waiting": False, "revision": answered_revision},
                      "resolved_waiting_false": {"waiting": False},
                      "answered_changed_waiting_false": {"waiting": False, "revision": answered_revision},
                      "resolved_changed_waiting_false": {"waiting": False}}
    for kind, changes in ((QUESTION, question_changes), (event_queue.KIND, review_changes)):
        if case in changes:
            saved = await _body(sqlite_db, kind)
            async with sqlite_db() as db:
                await repo.upsert(db, kind, "81", {**saved, **changes[case]})
    before = await _body(sqlite_db, QUESTION)
    before_review = await _body(sqlite_db)
    counts = await event_queue.progress()
    assert {k: counts[k] for k in ("total", "waiting_owner", "done", "left")} == {
        "total": 1, **{k: int(k == expected) for k in ("waiting_owner", "done", "left")},
    }
    assert counts.get("left_reasons", {}) == ({reason: 1} if reason else {})
    details = {"other_room": "different_room", "waiting_false": "waiting_flag_unset",
               "other_question": "different_prompt"}
    assert counts.get("question_mismatch_reasons", {}) == ({details[case]: 1} if case in details else {})
    assert await _body(sqlite_db, QUESTION) == before
    assert await _body(sqlite_db) == before_review
    now = await event_review.handover(81)
    if case in ("answered_waiting_false", "resolved_waiting_false"):
        assert now.decided
        assert not event_review._wanted(now.row, now.policy, now.previous)
        assert await _review() == ((0, 0), set())
        assert await _body(sqlite_db, QUESTION) == before
        assert await _body(sqlite_db) == before_review
    if case in ("answered_changed_waiting_false", "resolved_changed_waiting_false"):
        assert not now.decided
        assert event_review._wanted(now.row, now.policy, now.previous)


@pytest.mark.parametrize(("source", "meta"), [
    ("gmail", {"to": "payments+1@example.invalid"}),
    ("telegram", {"sender_id": 5683180860, "direction": "received", "sender_username": "@AutoPay_Telebot"}),
])
async def test_project_connectors_do_not_reach_review(sqlite_db, monkeypatch, source, meta):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    await _seed(sqlite_db, project="personal", source=source, meta=meta)
    assert await _review(2) == ((0, 0), set())
    assert await store.rows() == []
    assert not await _body(sqlite_db)
    assert not await _body(sqlite_db, QUESTION)
    assert not await deps.money_near(Decimal(50), "USD", NOW)
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1,81,'receipt',1,'owner')")
    assert not await deps.linked_receipts(1)


async def test_failed_review_waits_its_pause_and_changed_route_leaves_the_queue(sqlite_db, monkeypatch, role):
    await _seed(sqlite_db)
    real = event_review.question

    async def broken(*_args):
        raise RuntimeError("fixture")

    monkeypatch.setattr(event_review, "question", broken)
    assert await _review(2) == ((0, 1), set())
    body = await _body(sqlite_db)
    assert body["attempts"] == 1 and "decision" not in body
    assert await _review(2) == ((0, 0), set())  # пауза после сбоя ещё идёт
    for attempts in range(2, 9):  # предела попыток нет: после паузы событие берётся снова
        body = await _body(sqlite_db)
        async with sqlite_db() as s:
            await repo.upsert(s, event_queue.KIND, "81", {**body, "at": (NOW - timedelta(days=30)).isoformat()})
        assert await _review(2) == ((0, 1), set())
        assert (await _body(sqlite_db))["attempts"] == attempts
    async with sqlite_db() as s:
        await repo.upsert(s, event_queue.KIND, "81", {**await _body(sqlite_db), "at": (NOW - timedelta(days=30)).isoformat()})
    monkeypatch.setattr(event_review, "question", real)
    await sql(sqlite_db, "UPDATE inbox_items SET reaction='no_action'")
    assert await _review(2) == ((0, 0), set())
    assert "decision" not in await _body(sqlite_db) and await store.rows() == []


async def test_card_counts_only_exact_visible_event_ids(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db)
    async with sqlite_db() as db:
        for ref in ("081", "81x", "text", "9223372036854775808", "1" * 40):
            db.add(InboxItemRow(source_kind="event", source_ref=ref, status="decided", reaction="to_finance"))
    assert await deps_io.inbox_count() == 1
    await sql(sqlite_db, "UPDATE events SET triage_status='hidden' WHERE id=81")
    assert await deps_io.inbox_count() == 0
