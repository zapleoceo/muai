"""Synthetic regression for exact evidence hidden by automatic reconciliation."""
from __future__ import annotations

import json

import pytest
from console_kit import client, console_app
from dashboard.console.department import roles, store
from dashboard.console.finance import budget_agent, ledger, same_purchase
from dashboard.console.financier import engine_role, pair_agent, pair_proof
from dashboard.console.studio_team import state as st
from test_finance import URL
from test_financier_pair_agent import BANK, BODY, REF, setup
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
