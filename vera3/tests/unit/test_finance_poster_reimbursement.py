"""Внешнее возмещение Poster: один факт, без списания своих денег. Данные синтетические."""
from __future__ import annotations

from decimal import Decimal

import pytest
import test_finance_poster as kit
import test_finance_poster_mcp as mcp
from dashboard.console.finance import (
    calendar_facts,
    ledger,
    overview,
    poster,
    poster_names,
    poster_review,
    poster_rows,
    poster_sync,
)

pytestmark = pytest.mark.asyncio
agent, cafe, dashboard, server = mcp.agent, mcp.cafe, mcp.dashboard, mcp.server
signed = mcp.signed
ID, DECIDE = mcp.ID, mcp.DECIDE
saved, ledger_rows = mcp.saved, mcp.ledger_rows


async def reimburse(agent, seen, ident=ID, mine=True):
    return await agent.call(DECIDE, body={"id": ident, "seen": seen, "mine": mine,
                                          "purpose": "external_reimbursement"})


@pytest.mark.parametrize("method", ["cash", "account"])
async def test_external_refund_is_one_fact_without_a_false_pair(agent, cafe, method):
    cafe.rows["poster:" + poster.account_scope(), kit.TOPUP, "3"]["raw"]["method"] = method
    first = (await agent.read())["data"]
    before = await ledger_rows()
    facts = {key: dict(value) for key, value in cafe.rows.items()}
    answered = (await reimburse(agent, first["seen"]))["data"]
    assert (answered["kind"], answered["poster_direction"], answered["status"], answered["account"]) == (
        "refund", "income", "received", poster_names.ACCOUNT)
    assert answered["decision"]["purpose"] == "external_reimbursement"
    assert not {"counterpart", "unpaired", "match", "funded"} & answered.keys()
    bank = {"id": "synthetic-bank", "kind": "expense", "amount": answered["amount"],
            "currency": "VND", "movement_day": answered["movement_day"], "account_owner": "self",
            "account": "Test bank", "title": "Test", "origin": "ledger"}
    assert poster_rows.propose([answered], [bank]) == []
    assert "match" not in answered
    doc = await saved()
    assert (await reimburse(agent, first["seen"]))["data"] == answered
    assert await saved() == doc
    assert (await agent.read())["data"] == answered
    assert await ledger_rows() == before and cafe.rows == facts
    rows = (await overview.read())["items"]
    assert len([r for r in rows if r["id"] == ID]) == 1
    fact = next(r for r in calendar_facts.month_rows(rows, [], "2026-01") if r["id"] == ID)
    assert fact["state"] == calendar_facts.FACT
    assert calendar_facts.totals([fact], calendar_facts.FACT)["in"]["VND"] == Decimal("9")
    activity = calendar_facts.activity([fact])
    assert activity["refund"]["VND"] == 9 and not activity["income"] and not activity["expense"]


async def test_purpose_changes_require_a_fresh_agent_read_and_can_be_reopened(agent):
    first = (await agent.read())["data"]
    own = (await agent.decide(True, first["seen"]))["data"]
    assert (await reimburse(agent, first["seen"]))["status"] == 409
    refund = (await reimburse(agent, own["seen"]))["data"]
    assert (await agent.decide(True, own["seen"]))["status"] == 409
    own_again = (await agent.decide(True, refund["seen"]))["data"]
    assert own_again["poster_direction"] == "transfer" and own_again["counterpart"] == own["counterpart"]
    refund = (await reimburse(agent, own_again["seen"]))["data"]
    reopened = (await agent.decide(None, refund["seen"]))["data"]
    assert reopened["decision"] is None and reopened["poster_direction"] == "unknown"


@pytest.mark.parametrize("mine", [False, None])
async def test_external_purpose_requires_ownership(agent, mine):
    row = (await agent.read())["data"]
    before = await saved()
    assert (await reimburse(agent, row["seen"], mine=mine))["status"] == 422
    assert await saved() == before


async def test_external_purpose_rejects_dividend_and_nonpositive_topup(agent, cafe):
    ident = f"deposit:{kit.DIVIDEND}-6"
    row = (await agent.read(ident))["data"]
    assert (await reimburse(agent, row["seen"], ident))["status"] == 422
    for amount in (0, -9):
        cafe.rows["poster:" + poster.account_scope(), kit.TOPUP, "3"]["amount"] = amount
        row = (await agent.read())["data"]
        assert (await reimburse(agent, row["seen"]))["status"] == 422


async def test_source_change_invalidates_external_purpose_even_when_ownership_is_automatic(agent, cafe):
    ident = f"deposit:{kit.TOPUP}-1"
    row = (await agent.read(ident))["data"]
    await reimburse(agent, row["seen"], ident)
    cafe.flows["70"][0]["amount"] = "30000000"
    await poster_sync.tick()
    changed = (await agent.read(ident))["data"]
    assert changed["decision"] is None and changed["poster_direction"] == "transfer"
    assert changed["kind"] == kit.TOPUP


async def test_external_purpose_preserves_deposit_reconciliation(sqlite_db, cafe, monkeypatch):
    await kit.known(cafe, monkeypatch)
    row = await kit.poster_overview.one(f"deposit:{kit.TOPUP}-1")
    await kit.poster_overview.decide(poster_review.Decision(
        id=row["id"], seen=row["seen"], mine=True, purpose="external_reimbursement"))
    assert "сходится" in await kit.checks_status(ledger.today().isoformat())
