"""Synthetic regression for exact evidence hidden by automatic reconciliation."""
from __future__ import annotations

import asyncio
import json
from datetime import date
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.department import roles, store
from dashboard.console.finance import bidv, budget_agent, ledger, same_purchase
from dashboard.console.financier import (
    engine_role,
    pair_agent,
    pair_pending,
    pair_proof,
)
from dashboard.console.studio_team import state as st
from test_finance import URL
from test_finance_bidv import CARD, SENDER
from test_finance_pairs import post
from test_financier_pair_agent import BANK, BODY, REF, event, setup
from test_financier_pair_agent import scope as scope
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow


@pytest.mark.asyncio
@pytest.mark.parametrize("exact", [True, False])
@pytest.mark.parametrize("invalidate", ["source", "owner", "scope", "amount"])
async def test_exact_evidence_only_is_scheduled_and_visible_without_posting(sqlite_db, monkeypatch, invalidate, exact):
    ref, bank_id, answer = await setup(bank_text=BANK + (" Merchant reference: " + REF if exact else ""))
    async with get_session() as db:
        source = await db.get(EventRow, answer["receipt_event"])
        source.content_text = BODY + (" Merchant reference: " + REF + " Card ending in 1234" if exact else "")
    peer = f"evt-{bank_id}-0"
    before = await st.rows(ledger.STORE)
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    if exact:
        assert peer in page["attached"][ref]["evidence"]
    async with client(console_app()) as api:
        queue = (await api.get(URL + "/queue", params={"month": "2026-12"})).json()
        assert (ref not in {r["id"] for r in queue["items"]}) is exact
    await pair_agent.schedule()
    [run] = await store.rows()
    request = await engine_role.prepare(run)
    assert isinstance(request, roles.Request)
    done = await engine_role.apply({**run, "memo": request.memo}, roles.Answer(json.dumps(answer), {}))
    async with st.atomic():
        await done.effect()
    [proof] = await st.rows(same_purchase.STORE)
    assert proof["by"] == pair_proof.BY and proof["same"]
    async with client(console_app()) as api:
        history = (await api.get(URL + "/overview")).json()
        saved = next(r for r in history["items"] if r["id"] == ref)
        assert any(link["ref"] == peer and link["by"] == pair_proof.BY for link in saved["pair"]["links"])
        pairs = (await api.get(URL + "/pairs")).json()
        assert any({link["one"], link["two"]} == {ref, peer} for link in pairs["linked"])
    replay = await engine_role.apply({**run, "memo": request.memo}, roles.Answer(json.dumps(answer), {}))
    async with st.atomic():
        await replay.effect()
    await pair_agent.schedule()
    assert len(await store.rows()) == 1
    assert await st.rows(ledger.STORE) == before
    assert await st.rows(same_purchase.STORE) == [proof]

    if invalidate == "source":
        async with get_session() as db:
            source = await db.get(EventRow, bank_id)
            source.content_text += " changed source"
    elif invalidate == "scope":
        monkeypatch.setenv("VERA_FINANCE_SOURCES", "[]")
    elif invalidate == "amount":
        saved = await st.find(ledger.STORE, ref)
        await st.edit(ledger.STORE, ref, saved["rev"], {**saved, "amount": "2.21"})
    else:
        async with client(console_app()) as api:
            reply = await api.post(URL + "/pairs", json={"pairs": [{"one": ref, "two": peer, "same": False}]})
            assert reply.status_code == 200 and reply.json()["saved"] == 1
    async with client(console_app()) as api:
        history = (await api.get(URL + "/overview")).json()
        saved = next(r for r in history["items"] if r["id"] == ref)
        assert all(link["ref"] != peer for link in saved.get("pair", {}).get("links", []))
        pairs = (await api.get(URL + "/pairs")).json()
        assert not any({link["one"], link["two"]} == {ref, peer} for link in pairs["linked"])
    if invalidate != "amount":
        assert await st.rows(ledger.STORE) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(("historical", "ambiguous"), [(False, False), (True, False), (True, True)])
async def test_exact_retry_after_month_rollover(sqlite_db, monkeypatch, historical, ambiguous):
    structured = "" if historical else " Merchant reference: " + REF
    bank = await event("bank", BANK + structured, CARD, SENDER)
    if historical:
        await event("other-bank", BANK if ambiguous else BANK.replace(REF, "OTHER7Q9AA4"), CARD, SENDER)
    receipt = await event(
        "receipt", BODY + ("" if historical else structured + " Card ending in 1234"),
        "Payment receipt", "sample@merchant.example",
    )
    ref = f"evt-{receipt}-0"
    await post(ref, amount="2.20", account="Fixture Bank")
    row = await st.find(ledger.STORE, ref)
    await st.edit(ledger.STORE, ref, row["rev"], {
        **row, "account_key": bidv.fingerprint("fixture", "9876xx1234"),
    })
    answer = {
        "decision": "same", "receipt_event": receipt, "bank_event": bank, "reference": REF,
        "receipt_quote": "Clave de conciliación del comercio: " + REF,
        "bank_quote": "SAMPLESHOP *" + REF, "card_quote": "Medio de pago ···· 1234",
    }
    before = await st.rows(ledger.STORE)
    assert len(before) == 1
    async with client(console_app()) as api:
        queue = (await api.get(URL + "/queue", params={"month": "2026-12"})).json()
        if not historical:
            assert ref not in {row["id"] for row in queue["items"]}

    review = budget_agent.BudgetAgent.review
    cursors = []

    async def paged(month, before="", size=None, rows=None):
        cursors.append(before)
        return await review(month, before, 1, rows)

    if not historical:
        with monkeypatch.context() as first:
            first.setattr(budget_agent.BudgetAgent, "review", staticmethod(paged))
            first.setattr(pair_agent, "gather", AsyncMock(return_value="no_candidates"))
            await pair_agent.schedule()
        assert any(cursors)
        assert await st.find(pair_pending.EXACT_PENDING, ref)
    assert not await store.rows()
    monkeypatch.setattr(ledger, "today", lambda: date(2027, 7, 1))
    if historical:
        assert not await pair_pending.remember_historical("evt-9999-0")
        bundle = await pair_agent.load(ref, [])
        assert len(bundle.views) == 2
        assert not bundle.saved.get("merchant_ref") and not bundle.saved.get("card")
        assert await pair_pending.remember_historical(ref)
    await pair_agent.schedule()
    [run] = await store.rows()
    request = await engine_role.prepare(run)
    assert isinstance(request, roles.Request)
    done = await engine_role.apply(
        {**run, "memo": request.memo}, roles.Answer(json.dumps(answer), {})
    )

    async def deliver() -> None:
        async with st.atomic():
            await done.effect()

    await asyncio.gather(deliver(), deliver())
    state = await st.find(pair_agent.STATE, pair_agent.state_key(ref))
    if ambiguous:
        assert state["decision"] == "owner"
        assert not await st.rows(same_purchase.STORE)
        assert await st.rows(ledger.STORE) == before
        return
    assert state["decision"] == "confirmed"
    await pair_agent.schedule()
    assert len(await store.rows()) == len(await st.rows(same_purchase.STORE)) == 1
    assert await st.rows(ledger.STORE) == before
    peer = f"evt-{bank}-0"
    async with client(console_app()) as api:
        history = (await api.get(URL + "/overview")).json()
        saved = next(row for row in history["items"] if row["id"] == ref)
        assert [link["ref"] for link in saved["pair"]["links"]] == [peer]
        pairs = (await api.get(URL + "/pairs")).json()
        links = [link for link in pairs["linked"] if {link["one"], link["two"]} == {ref, peer}]
        assert len(links) == 1


@pytest.mark.asyncio
async def test_addressed_retry_after_a_finished_investigation(sqlite_db, monkeypatch):
    """An admitted retry is taken once by the daily pass, and the trace names the refused check."""
    bank = await event("bank", BANK, CARD, SENDER)
    await event("other-bank", BANK.replace(REF, "OTHER7Q9AA4"), CARD, SENDER)
    receipt = await event("receipt", BODY, "Payment receipt", "sample@merchant.example")
    ref = f"evt-{receipt}-0"
    await post(ref, amount="2.20", account="Fixture Bank")
    row = await st.find(ledger.STORE, ref)
    await st.edit(ledger.STORE, ref, row["rev"], {
        **row, "account_key": bidv.fingerprint("fixture", "9876xx1234"),
    })
    answer = {
        "decision": "same", "receipt_event": receipt, "bank_event": bank, "reference": REF,
        "receipt_quote": "Clave de conciliación del comercio: " + REF,
        "bank_quote": "SAMPLESHOP *" + REF, "card_quote": "Medio de pago ···· 1234",
    }
    before = await st.rows(ledger.STORE)
    monkeypatch.setattr(ledger, "today", lambda: date(2027, 7, 1))

    async def investigate(run, reply) -> None:
        request = await engine_role.prepare(run)
        assert isinstance(request, roles.Request)
        done = await engine_role.apply({**run, "memo": request.memo}, roles.Answer(json.dumps(reply), {}))
        async with st.atomic():
            await done.effect()

    assert await pair_pending.remember_historical(ref)
    first = (await st.find(pair_pending.EXACT_PENDING, ref))["retry"]
    assert await pair_pending.remember_historical(ref)
    assert (await st.find(pair_pending.EXACT_PENDING, ref))["retry"] == first
    assert await pair_pending.progress() == {"remembered": 1, "stages": {"not_scheduled": 1}}
    await pair_agent.schedule()
    [run] = await store.rows()
    await investigate(run, {**answer, "card_quote": "Medio de pago ···· 5678"})
    state = await st.find(pair_agent.STATE, pair_agent.state_key(ref))
    assert (state["decision"], state["stage"], state["retry"]) == ("owner", "proof_refused:card_quote", first)
    assert await pair_pending.progress() == {"remembered": 1, "stages": {"proof_refused:card_quote": 1}}
    await pair_agent.schedule()
    assert len(await store.rows()) == 1  # the same sources are not investigated again by themselves

    assert await pair_pending.remember_historical(ref)
    assert (await st.find(pair_pending.EXACT_PENDING, ref))["retry"] != first
    assert await pair_pending.progress() == {"remembered": 1, "stages": {"retry_not_scheduled": 1}}
    await pair_agent.schedule()
    runs = await store.rows()
    assert len(runs) == 2
    await pair_agent.schedule()
    assert len(await store.rows()) == 2
    [again] = [item for item in runs if item["id"] != run["id"]]
    await investigate(again, answer)
    state = await st.find(pair_agent.STATE, pair_agent.state_key(ref))
    assert (state["decision"], state["stage"]) == ("confirmed", "confirmed")
    assert await pair_pending.progress() == {"remembered": 1, "stages": {"confirmed": 1}}
    assert len(await st.rows(same_purchase.STORE)) == 1
    assert await pair_pending.remember_historical(ref)
    await pair_agent.schedule()
    assert len(await store.rows()) == 2  # a proven purchase is never queued again
    assert len(await st.rows(same_purchase.STORE)) == 1
    assert await st.rows(ledger.STORE) == before
