"""A merchant receipt flattened to one paragraph against a posted bank purchase. Every text, number and sum is invented."""
from __future__ import annotations

import json
import re

import pytest
from console_kit import client, console_app
from dashboard.console.department import roles, store
from dashboard.console.finance import bidv, budget_agent, ledger, same_purchase
from dashboard.console.financier import (
    engine_role,
    pair_agent,
    pair_pending,
    pair_proof,
    pair_receipt,
    pair_sources,
)
from dashboard.console.studio_team import state as st
from sqlalchemy import delete
from test_finance import URL
from test_finance_bidv import CARD, SENDER
from test_finance_pairs import post
from test_financier_pair_agent import (  # noqa: F401  (scope is an autouse fixture)
    BANK,
    REF,
    event,
    scope,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_money import EventMoneyRow

OWN = "9876xx1234"
# Repeated total, goods, subtotal, delivery, fee and discount in one paragraph with the padding of an HTML letter.
PREFIX = (f"Terima  kasih \u00a0 Total dibayar USD 2.20 \t Nomor pesanan {REF} Kopi susu USD 1.50 Roti USD 0.60 "
          "Subtotal pesanan USD 2.10   Ongkos kirim USD 0.30 Biaya layanan USD 0.10 Potongan USD 0.30 "
          "Dibayar dengan MasterCard 1234 USD 2.20")
SUFFIX = (f"Cảm ơn bạn Tổng cộng 2.20 USD Mã đơn hàng {REF} Cà phê 1.50 USD Bánh 0.60 USD Tạm tính 2.10 USD "
          "Phí giao hàng 0.30 USD Phí nền tảng 0.10 USD Giảm giá 0.30 USD Thanh toán MasterCard 1234 2.20 USD")


def claims(receipt_id: int, bank_id: int, text: str = PREFIX, **change) -> dict:
    prefix = text.startswith("Terima")
    return {"decision": "same", "receipt_event": receipt_id, "bank_event": bank_id, "reference": REF,
            "receipt_quote": ("Nomor pesanan " if prefix else "Mã đơn hàng ") + REF, "bank_quote": "SAMPLESHOP *" + REF,
            "card_quote": "MasterCard 1234", "total_quote": "Total dibayar USD 2.20" if prefix else "Tổng cộng 2.20 USD", **change}


async def posted(text: str = PREFIX, *, owner: str = "unknown", subject: str = "Your E-Receipt") -> tuple[int, int, str]:
    receipt_id = await event("receipt", text, subject, "sales@merchant.example", owner=owner)
    bank_id = await event("notice", BANK, CARD, SENDER)
    ref = f"evt-{bank_id}-0"
    await post(ref, amount="2.20", account="Fixture Bank")
    saved = await st.find(ledger.STORE, ref)
    await st.edit(ledger.STORE, ref, saved["rev"], {**saved, "account_key": bidv.fingerprint("fixture", OWN)})
    return receipt_id, bank_id, ref


async def answered(answer: dict) -> None:
    [run] = await store.rows()
    request = await engine_role.prepare(run)
    assert isinstance(request, roles.Request)
    done = await engine_role.apply({**run, "memo": request.memo}, roles.Answer(json.dumps(answer), {}))
    async with st.atomic():
        await done.effect()


async def stage(ref: str) -> str:
    return (await st.find(pair_agent.STATE, pair_agent.state_key(ref)))["stage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [PREFIX, SUFFIX])
@pytest.mark.parametrize("owner", ["self", "unknown"])
async def test_one_paragraph_reaches_the_agent_and_links_without_new_postings(sqlite_db, text, owner):
    receipt_id, bank_id, ref = await posted(text, owner=owner)
    before = await st.rows(ledger.STORE)
    await pair_agent.schedule()
    [run] = await store.rows()
    request = await engine_role.prepare(run)
    payload = json.loads(request.messages[1]["content"])["result"]
    [view] = payload["candidates"]
    assert payload["bank_event"] == bank_id and view["receipt_event"] == receipt_id
    assert view["receipt_text"] == " ".join(text.split())  # every sum with its label, one paragraph, no padding
    await answered(claims(receipt_id, bank_id, text))
    assert await stage(ref) == "confirmed"
    [doc] = await st.rows(same_purchase.STORE)
    assert doc["same"] and doc["by"] == pair_proof.BY and f"evt-{bank_id}-0" in doc["pair"]
    assert REF not in str(doc) and "1234" not in str(doc["agent_evidence"]["components"])
    assert await st.rows(ledger.STORE) == before  # neither the total nor its parts are posted
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert not [i for i in page["items"] if i["id"].startswith(f"evt-{receipt_id}-")]
    assert any(k.startswith(f"evt-{receipt_id}-") for k in page["attached"][ref]["evidence"])
    async with client(console_app()) as api:
        assert (await api.get(URL + "/queue", params={"month": "2026-12"})).json()["count"] == 0
    await pair_agent.schedule()
    assert len(await store.rows()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "code"), [
    ({"total_quote": None}, "total_quote"),
    ({"total_quote": "Subtotal pesanan USD 2.10"}, "total_quote"),
    ({"total_quote": "Roti USD 0.60 Subtotal pesanan USD 2.10"}, "total_quote"),
    ({"total_quote": "Total harga USD 2.20"}, "total_quote"),
    ({"total_quote": "USD 2.20"}, "total_quote"),
    ({"card_quote": "MasterCard 5678"}, "card_quote"),
    ({"receipt_quote": "Order " + REF}, "receipt_quote"),
    ({"reference": "OTHER77A9"}, "reference_absent_in_bank"),
])
async def test_claims_about_a_paragraph_stay_literal(sqlite_db, change, code):
    receipt_id, bank_id, ref = await posted()
    await pair_agent.schedule()
    await answered({k: v for k, v in claims(receipt_id, bank_id, **change).items() if v is not None})
    assert await stage(ref) == "proof_refused:" + code
    assert not await st.rows(same_purchase.STORE) and len(await st.rows(ledger.STORE)) == 1


@pytest.mark.asyncio
async def test_total_may_be_quoted_next_to_the_card(sqlite_db):
    receipt_id, bank_id, ref = await posted()
    await pair_agent.schedule()
    await answered(claims(receipt_id, bank_id, total_quote="Dibayar dengan MasterCard 1234 USD 2.20"))
    assert await stage(ref) == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "code"), [
    (PREFIX.replace("1234", "5678"), "card_quote"),
    (PREFIX + " Visa 5678", "receipt_card_not_single"),
    (PREFIX.replace("MasterCard 1234", "ID 1234"), "card_quote"),
])
async def test_unconfirmed_card_never_links(sqlite_db, text, code):
    receipt_id, bank_id, ref = await posted(text)
    await pair_agent.schedule()
    await answered(claims(receipt_id, bank_id))
    assert await stage(ref) == "proof_refused:" + code and not await st.rows(same_purchase.STORE)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_order", [False, True])
async def test_another_purchase_of_the_same_sum(sqlite_db, same_order):
    other = PREFIX if same_order else PREFIX.replace(REF, "OTHER77A9")
    other_id = await event("other", other, "Your E-Receipt", "sales@merchant.example", owner="unknown")
    receipt_id, bank_id, ref = await posted()
    await pair_agent.schedule()
    if same_order:  # two receipts of one number: code does not choose
        await answered(claims(receipt_id, bank_id))
        assert await stage(ref) == "proof_refused:second_receipt_candidate"
        assert not await st.rows(same_purchase.STORE)
        return
    bundle = await pair_agent.load(ref, [])
    assert {view["receipt_event"] for view in bundle.views} == {receipt_id, other_id}
    wrong = claims(other_id, bank_id, reference="OTHER77A9", receipt_quote="Nomor pesanan OTHER77A9")
    assert pair_proof.inspect(bundle.saved, bundle.documents, wrong, bundle.book, bundle.docs) == "reference_absent_in_bank"
    await answered(claims(receipt_id, bank_id))
    [doc] = await st.rows(same_purchase.STORE)
    assert not any(k.startswith(f"evt-{other_id}-") for k in doc["pair"])
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert [i for i in page["items"] if i["id"].startswith(f"evt-{other_id}-")]  # stays a question of its own


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "options", "code"), [
    (PREFIX, {"owner": "other"}, "candidate_source:other_payer"),
    (PREFIX + " verification code", {}, "candidate_source:login_code"),
    (PREFIX + " veranda", {}, "candidate_source:sensitive"),
    (PREFIX + " x" * 3000, {}, "candidate_source:too_long"),
    (PREFIX, {"subject": "Fwd: Your E-Receipt"}, "candidate_source:issuer"),
    (PREFIX, {"subject": "Receipt: refund"}, "no_candidates:receipt_subject"),
    (PREFIX + " Payment failed", {}, "no_candidates:receipt_declined"),
    (PREFIX + " Status: pending", {}, "no_candidates:receipt_hold"),
    (PREFIX + " Save up to 5%", {}, "no_candidates:receipt_offer"),
    (PREFIX + " Kurs EUR 2.00", {}, "no_candidates:receipt_currency"),
    (SUFFIX.replace("Tổng cộng 2.20", "Tổng cộng 2.50"), {}, "no_candidates:receipt_other_total"),
    (PREFIX.replace("2.20", "2.30"), {}, "no_candidates:receipt_amount_unproven"),
    ("Terima kasih", {}, "no_candidates:receipt_no_amounts"),
])
async def test_each_refusal_before_the_agent_names_its_step(sqlite_db, text, options, code):
    _, _, ref = await posted(text, **options)
    await st.put(pair_pending.EXACT_PENDING, ref, {})
    # A purchase refused before the codes existed gets its code on the next pass, from the same sources.
    row = next(r for r in await st.rows(ledger.STORE) if r["id"] == ref)
    await pair_agent._state(ref, pair_agent.group_mark(row), "unavailable", "owner", "", "sources_unavailable")
    await pair_agent.schedule()
    assert await stage(ref) == "sources_unavailable:" + code
    assert not await store.rows() and not await st.rows(same_purchase.STORE)
    assert (await pair_pending.progress())["stages"] == {"sources_unavailable:" + code: 1}


@pytest.mark.asyncio
async def test_hidden_mail_is_never_shown(sqlite_db):
    receipt_id, _, ref = await posted()
    async with get_session() as db:
        (await db.get(EventRow, receipt_id)).triage_status = "hidden"
    assert await pair_agent.gather(ref, []) == "no_candidates:no_other_source"
    assert await pair_sources.read({receipt_id}, frozenset()) == ({}, {receipt_id: "not_permitted"})


@pytest.mark.asyncio
async def test_own_side_refusals_are_named(sqlite_db, monkeypatch):
    receipt_id, _, ref = await posted()
    assert await pair_agent.gather("evt-999-0", []) == "saved_ineligible"
    with monkeypatch.context() as patch:
        patch.setattr(pair_sources, "LIMIT", 1)
        assert await pair_agent.gather(ref, []) == "too_many_candidates"
    await post(f"evt-{receipt_id}-0", amount="2.20", account="Fixture Bank")
    assert await pair_agent.gather(ref, []) == "no_candidates:already_posted"
    for key, account in (("seed", bidv.fingerprint("fixture", OWN)), (ref, "other-account")):
        if key == "seed":
            await post(key, amount="999", account="Fixture Bank")
        saved = await st.find(ledger.STORE, key)
        await st.edit(ledger.STORE, key, saved["rev"], {**saved, "account_key": account})
    assert await pair_agent.gather(ref, []) == "posted_bank"


async def unindex(ident: int) -> None:
    async with get_session() as db:
        await db.execute(delete(EventMoneyRow).where(EventMoneyRow.event_id == ident))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [PREFIX, PREFIX.replace("USD 2.20", "USD 2,20")])
async def test_receipt_without_a_money_index_row_is_still_a_candidate(sqlite_db, text):
    """The index is filled by backfills: Finance shows the lines of such a letter, so the search must find it too."""
    receipt_id, bank_id, ref = await posted(text)
    await unindex(receipt_id)
    await pair_agent.schedule()
    bundle = await pair_agent.load(ref, [])
    assert [view["receipt_event"] for view in bundle.views] == [receipt_id]
    await answered(claims(receipt_id, bank_id, text, total_quote=text[text.index("Total"):text.index(" \t Nomor")]))
    assert await stage(ref) == "confirmed"
    assert len(await st.rows(same_purchase.STORE)) == 1 and len(await st.rows(ledger.STORE)) == 1
    # The link stays readable: the same search finds no source outside the proof.
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert any(k.startswith(f"evt-{receipt_id}-") for k in page["attached"][ref]["evidence"])


@pytest.mark.asyncio
async def test_unindexed_refused_receipt_names_its_code(sqlite_db):
    receipt_id, _, ref = await posted(owner="other")
    await unindex(receipt_id)
    assert await pair_agent.gather(ref, []) == "candidate_source:other_payer"


@pytest.mark.asyncio
async def test_empty_search_reports_impersonal_sizes(sqlite_db):
    receipt_id, _, ref = await posted("Katalog 2.20 kg")  # the digits of the sum, but no money at all
    await unindex(receipt_id)
    await st.put(pair_pending.EXACT_PENDING, ref, {})
    await pair_agent.schedule()
    code = "sources_unavailable:no_candidates:no_other_source"
    assert await stage(ref) == code
    progress = await pair_pending.progress()
    sizes = progress["sizes"][code]
    assert sizes["scanned"] >= 1 and sizes["read"] == 1 and "unindexed" not in sizes
    assert sum(n for name, n in sizes.items() if name.startswith("unmatched_")) >= 1
    assert "2.20" not in str(progress) and REF not in str(progress)


@pytest.mark.asyncio
async def test_remembered_purchase_that_is_not_eligible_says_so(sqlite_db):
    _, _, ref = await posted()
    saved = await st.find(ledger.STORE, ref)
    await st.edit(ledger.STORE, ref, saved["rev"], {**saved, "payer": "unknown"})
    await st.put(pair_pending.EXACT_PENDING, ref, {})
    await pair_agent.schedule()
    assert await stage(ref) == "sources_unavailable:saved_ineligible"


def test_amount_prefilter_covers_separators():
    for amount, written in (("2.20", "2,2"), ("1234567.00", "1 234.567"), ("50000", "50000"), ("1500.05", "1,500.05")):
        assert re.search(pair_sources._amount_pattern(amount), written)


def test_total_quote_holds_one_labelled_sum():
    saved = {"currency": "USD", "amount": "2.20"}
    assert pair_receipt.total_quoted("Total dibayar USD 2.20", "x Total dibayar USD 2.20", saved)
    assert not pair_receipt.total_quoted(2.20, "2.20", saved)
