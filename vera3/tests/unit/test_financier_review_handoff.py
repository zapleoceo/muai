"""Typed curator review: existing signed identity, real queued event and canonical receipt only."""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import AsyncMock

import pytest
import test_pult_mcp as pult
from dashboard.console.department import roles, store
from dashboard.console.financier import (
    engine_role,
    event_evidence,
    event_queue,
    event_review,
    review_handoff,
)
from dashboard.console.studio_team import repo
from fastapi import HTTPException
from financier_support import NOW, sql
from test_financier_events import _body, _review, _seed
from test_mcp_auth import CODEX_TOKEN
from vera_shared.db.models import EventRow
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.office.intake_common import office_room
from vera_shared.pult_bridge import ACTOR, SEAT, VIA_MCP
from vera_shared.room.lease_instances import register_instance

signed, dashboard = pult.signed, pult.dashboard
pytestmark = pytest.mark.asyncio
READ = "GET finance/financier/evidence-reviews"
DETAIL = "GET finance/financier/evidence-reviews/{event_id}"
WRITE = "POST finance/financier/evidence-reviews/{event_id}"


@pytest.fixture(autouse=True)
def finance_role(monkeypatch):
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)


@contextmanager
def keeper(actor="dot", session="DOT"):
    a, s, v = ACTOR.set(actor), SEAT.set({"session": session}), VIA_MCP.set(True)
    try:
        yield
    finally:
        ACTOR.reset(a)
        SEAT.reset(s)
        VIA_MCP.reset(v)


async def seeded(db, *, project="personal", tx=None, legacy=False):
    await _seed(db, project=project, money=False, tx_id=tx)
    if tx is not None:
        await sql(db, "INSERT INTO fin_accounts VALUES (1, 'Mine', 'USD', 'mono:k1')")
        await sql(db, "INSERT INTO fin_transactions VALUES (41, 1, 'statement', '2026-12-19 10:00:00', '2026-12-19', 25, 'USD', 'Fixture sender', 'Fixture payment')")
    async with db() as s:
        await repo.upsert(s, QUESTION, "81", {"room": office_room(), "event_id": 81, "status": "answered",
            "question": "Что учитывать?", "answer": "Fixture already answered", "answered_at": NOW.isoformat(),
            "answered_by": "dot", "via_mcp": True})
    now = await event_review.handover(81)
    evidence = {"input": event_evidence.input_key(now.row, now.policy), "status": "candidate" if legacy else "unavailable"}
    if legacy:
        evidence["provenance"] = {"candidates": [{"id": "evt-82-0", "source_event": 82, "settled_on": "2026-12-19",
            "issuer_proof_verified": True, "current_event_link": False}]}
    assert await event_review.save(now.row, now.policy, now.previous, ("clarify", "Нет подтверждённой связи"), evidence=evidence)
    return await _body(db, QUESTION)


async def test_signed_private_seat_only_and_exact_candidate_consumed_without_model(dashboard, sqlite_db):
    original = await seeded(sqlite_db, legacy=True)
    # The signed transport derives the handle/seat, not a request field. Shared dot w/o keeper seat is denied.
    dot = (await register_instance(principal="dot", session="DOT"))["instance"]
    other = (await register_instance(principal="dot", session="developer-fixture"))["instance"]
    async with pult._open_client() as client:
        async def call(op, *, actor="dot", instance=dot, **kw):
            return (await pult._tool(client, op, token=CODEX_TOKEN + "h", hub=actor, instance=instance, **kw))["structuredContent"]

        assert (await call(READ, instance=None))["status"] == 403
        assert (await call(READ, instance=other))["status"] == 403
        assert (await call(READ, actor="claude-duet", instance=None))["status"] == 200
        response = await call(READ)
        item, = response["data"]["items"]
        assert item["scope"] == "personal_evidence" and item["candidates"][0]["id"] == "evt-82-0"
        assert "Fixture already answered" not in str(response) and "secret message" not in str(response)
        body = {"snapshot": item["snapshot"], "outcome": "candidate", "basis": "existing_candidate", "reference": "evt-82-0"}
        assert (await call(WRITE, path={"event_id": 81}, body={**body, "reference": "other"}))["status"] == 422
        assert (await call(WRITE, path={"event_id": 81}, body={**body, "snapshot": "0"*32}))["status"] == 409
        saved = await call(WRITE, path={"event_id": 81}, body=body)
        assert saved["data"]["receipt"]["reviewer"] == {"principal": "dot", "session": "DOT"}
        assert saved["data"]["receipt"]["status"] == "pending"
        assert (await call(WRITE, path={"event_id": 81}, body=body))["data"]["repeated"]
        conflicting = {"snapshot": item["snapshot"], "outcome": "unresolved", "basis": "missing_identity"}
        assert (await call(WRITE, path={"event_id": 81}, body=conflicting))["status"] == 409
        assert await _review() == ((1, 0), set())
        consumed = (await call(DETAIL, path={"event_id": 81}))["data"]["receipt"]
        assert (consumed["status"], consumed["result"], consumed["validation"]) == ("consumed", "candidate", "prior_candidate_reference")
        assert (await call(WRITE, path={"event_id": 81}, body=body))["data"]["repeated"]
    result = await _body(sqlite_db)
    assert result["decision"] == "clarify" and result["reviewer_receipt"] == consumed
    assert await _review() == ((0, 0), set()) and not await store.rows()
    assert await _body(sqlite_db, QUESTION) == original
    assert (await event_queue.progress())["reviewer_outcomes"] == {"candidate": 1}
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_transactions") == [(0,)]


@pytest.mark.parametrize("outcome,basis,expected", [("no_operation", "project_only", "unresolved"),
    ("unresolved", "missing_purpose", "unresolved"), ("denied", "source_denied", "denied"),
    ("candidate", "possible_match", "candidate")])
async def test_business_scope_review_is_typed_not_finance_proof(sqlite_db, outcome, basis, expected):
    original = await seeded(sqlite_db, project="veranda")
    with keeper(actor="claude-duet", session="Duet"):
        item, = (await review_handoff.queue())["items"]
        assert item["scope"] == "business_scope"
        with pytest.raises(HTTPException) as denied:
            await review_handoff.submit(81, review_handoff.Review(snapshot=item["snapshot"], outcome="already_recorded", basis="same_source", reference="tx:41"))
        assert denied.value.status_code == 422
        await review_handoff.submit(81, review_handoff.Review(snapshot=item["snapshot"], outcome=outcome, basis=basis))
        assert await _review() == ((1, 0), set())
        receipt = (await review_handoff.detail(81))["receipt"]
        assert receipt["result"] == expected and receipt["basis"] == basis
    assert (await _body(sqlite_db))["decision"] == "clarify"
    assert await _review() == ((0, 0), set()) and not await store.rows()
    assert await _body(sqlite_db, QUESTION) == original


@pytest.mark.parametrize("proof,expected", [("tx:41", "verified_already_recorded"), ("tx:42", "unresolved")])
async def test_canonical_existing_link_only_can_be_excluded(sqlite_db, proof, expected):
    original = await seeded(sqlite_db, tx=41)
    with keeper():
        item, = (await review_handoff.queue())["items"]
        body = review_handoff.Review(snapshot=item["snapshot"], outcome="already_recorded", basis="same_source", reference=proof)
        await review_handoff.submit(81, body)
        assert await _review() == ((1, 0), set())
        result = await _body(sqlite_db)
        assert result["reviewer_receipt"]["result"] == expected
        assert result["reviewer_receipt"]["validation"] == ("canonical_same_source" if expected.startswith("verified") else "canonical_proof_missing")
        assert result["decision"] == ("exclude" if expected.startswith("verified") else "clarify")
        assert (await review_handoff.detail(81))["receipt"] == result["reviewer_receipt"]
        assert (await review_handoff.submit(81, body))["repeated"]
    assert await _review() == ((0, 0), set()) and not await store.rows()
    assert await _body(sqlite_db, QUESTION) == original
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_transactions") == [(1,)]
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]


async def test_changed_current_source_rejects_and_stales_the_receipt_without_model(sqlite_db):
    await seeded(sqlite_db, project="veranda")
    with keeper():
        item, = (await review_handoff.queue())["items"]
        body = review_handoff.Review(snapshot=item["snapshot"], outcome="no_operation", basis="project_only")
        await review_handoff.submit(81, body)
        async with sqlite_db() as db:
            (await db.get(EventRow, 81)).content_text = "Changed source evidence"
        with pytest.raises(HTTPException) as changed:
            await review_handoff.submit(81, body)
        assert changed.value.status_code == 409
        assert await _review() == ((1, 0), set())
        result = await _body(sqlite_db)
        assert result["reviewer_receipt"]["status"] == "stale" and result["decision"] == "clarify"
        new, = (await review_handoff.queue())["items"]
        assert new["snapshot"] != item["snapshot"] and new["receipt"] is None
    assert not await store.rows()


@pytest.mark.parametrize("same_source", [True, False])
async def test_canonical_no_operation_requires_existing_validator_for_this_source(sqlite_db, monkeypatch, same_source):
    await seeded(sqlite_db, project="veranda")
    # Simulate the existing verified-project classification and its source validator.
    # Its own live database rules are tested independently; the receipt cannot replace it.
    real = event_queue.handoffs

    async def admitted(db, **kw):
        return [{**row, "business": True} for row in await real(db, **kw)]

    monkeypatch.setattr(event_queue, "handoffs", admitted)
    checked = AsyncMock(return_value={"id": 81 if same_source else 82, "staff": False, "content": "status info", "triage": {}})
    monkeypatch.setattr(review_handoff.event_outcome, "dropped", checked)
    with keeper():
        item, = (await review_handoff.queue())["items"]
        await review_handoff.submit(81, review_handoff.Review(snapshot=item["snapshot"], outcome="no_operation", basis="project_only"))
        assert await _review() == ((1, 0), set())
        result = await _body(sqlite_db)
        assert result["decision"] == (event_queue.NO_OPERATION if same_source else "clarify")
        assert result["reviewer_receipt"]["result"] == ("verified_no_operation" if same_source else "unresolved")
    checked.assert_awaited_once()
    assert not await store.rows()
