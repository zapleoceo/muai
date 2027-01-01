"""Canonical horizontal whitespace in synthetic pair evidence; raw provenance stays unchanged."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest
from dashboard.console.finance import evidence_links
from dashboard.console.financier import pair_agent, pair_proof
from dashboard.console.financier import pair_sources as src

REFERENCE = "SYNTH9REF42"
SAVED_ID = "evt-1-0"
BANK_ID = "evt-2-0"
SPACES = ("\u00a0", "\u202f")


def _saved() -> dict:
    return {
        "id": SAVED_ID,
        "kind": "expense",
        "title": "Synthetic receipt",
        "amount": "25.00",
        "currency": "USD",
        "day": "2026-12-03",
        "movement_day": "2026-12-03",
        "origin": "ledger",
        "payer": "self",
        "account_owner": "self",
        "account": "Synthetic card",
        "account_key": "own-card",
    }


def _bank() -> dict:
    return {
        **_saved(),
        "id": BANK_ID,
        "title": "Synthetic bank notice",
        "classification": "receipt",
        "card": "1234",
        "bank_code": "AUTH99",
    }


def _documents(space: str, card_line: str | None = None) -> dict[int, dict]:
    card_line = card_line or f"MasterCard{space}····{space}1234"
    content = f"Total paid: 25.00 USD\n{card_line}\nMerchant reference: {REFERENCE}"
    return {1: {"id": 1, "content": content}, 2: {"id": 2, "content": "Synthetic bank source"}}


def _answer() -> dict:
    return {
        "decision": "same",
        "receipt_event": 1,
        "bank_event": 2,
        "reference": REFERENCE,
        "receipt_quote": f"Merchant reference: {REFERENCE}",
        "bank_quote": f"Shop {REFERENCE}",
        "card_quote": "MasterCard ···· 1234",
    }


def _patch_bank(monkeypatch, bank: dict) -> None:
    def read(row: dict, own: frozenset[str]) -> tuple[dict, str] | None:
        assert own == frozenset({"own-card"})
        return (bank, f"Shop {REFERENCE}") if row["id"] == 2 else None

    monkeypatch.setattr(src, "bank", read)


@pytest.mark.asyncio
@pytest.mark.parametrize("space", SPACES)
async def test_prompt_proof_and_recheck_share_canonical_view(space, monkeypatch):
    saved, bank = _saved(), _bank()
    documents = _documents(space)
    original = deepcopy(documents)
    _patch_bank(monkeypatch, bank)

    async def read_sources(ids: set[int], own: frozenset[str]) -> dict[int, dict]:
        assert own == frozenset({"own-card"})
        return {ident: documents[ident] for ident in ids}

    async def near_ids(row: dict, own: frozenset[str]) -> set[int]:
        assert row["id"] == SAVED_ID and own == frozenset({"own-card"})
        return set(documents)

    monkeypatch.setattr(src, "sources", read_sources)
    monkeypatch.setattr(src, "near_ids", near_ids)
    views = [{
        "event_id": 2,
        "descriptor": f"Shop {REFERENCE}",
        "card_last4": "1234",
        "amount": "25.00",
        "currency": "USD",
        "date": "2026-12-03",
        "confirmed_bank": True,
    }]
    bundle = pair_agent.Bundle(saved, documents, [saved], [], views, "stamp", "Synthetic rules")

    async def load(ref: str, options: list[str]) -> pair_agent.Bundle:
        assert (ref, options) == (SAVED_ID, [])
        return bundle

    monkeypatch.setattr(pair_agent, "load", load)
    request = await pair_agent.prepare({"data": {"payload": {"ref": SAVED_ID, "options": [], "stamp": "stamp"}}})
    evidence = json.loads(request.messages[1]["content"])["result"]
    receipt_text = evidence["receipt_text"]
    assert "MasterCard ···· 1234" in receipt_text
    assert all(marker not in receipt_text for marker in SPACES)

    proof = pair_proof.inspect(saved, documents, _answer(), [saved], [])
    assert isinstance(proof, dict) and proof["pair"] == [SAVED_ID, BANK_ID]
    assert proof["agent_evidence"]["sources"] == {str(n): src.mark(row) for n, row in original.items()}

    linked = await evidence_links.read([saved], [proof])
    assert [(kept["id"], candidate["id"], doc) for kept, candidate, doc in linked] == [(SAVED_ID, BANK_ID, proof)]
    assert documents == original
    assert space in documents[1]["content"]


@pytest.mark.parametrize(("case", "expected"), [
    ("wrong_card", "card_quote"),
    ("wrong_mask", "card_mask"),
    ("wrong_quote", "receipt_quote"),
])
def test_wrong_card_mask_and_nonliteral_quote_are_still_refused(case, expected, monkeypatch):
    saved, bank, space = _saved(), _bank(), "\u00a0"
    documents = _documents(space)
    answer = _answer()
    if case == "wrong_card":
        documents = _documents(space, f"MasterCard{space}····{space}9999")
        answer["card_quote"] = "MasterCard ···· 9999"
    elif case == "wrong_mask":
        documents = _documents(space, f"MasterCard{space}1234")
        answer["card_quote"] = "MasterCard 1234"
    else:
        answer["receipt_quote"] = f"Merchant reference:  {REFERENCE}"
    _patch_bank(monkeypatch, bank)
    assert pair_proof.inspect(saved, documents, answer, [saved], []) == expected
