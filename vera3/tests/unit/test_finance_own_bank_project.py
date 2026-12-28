"""A confirmed own-bank notice is not lost when triage gave it a wrong project. Synthetic data only."""
from __future__ import annotations

import re
from datetime import datetime

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    bidv,
    budget_agent,
    ledger,
    letter_extract,
    letter_query,
)
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E

SENDER = "<care@bidv.com.vn>"
CARD = "BIDV - THÔNG BÁO GIAO DỊCH THẺ THÀNH CÔNG"
WITHIN = "Winthin BIDV transfer receipt"
AT = datetime(2026, 1, 4, 5)
BODY = ("Số thẻ/ Card Number : 1111xx2222 Chủ thẻ/ Name of cardholder : OWNER SAMPLE "
        "Giao dịch/ Transaction type : Retail Số tiền giao dịch gốc/ Original amount : 250,000 VND "
        "Trạng thái giao dịch/ Transaction status : Thành công/ Successfully Vào lúc/ Time : 03/01/2026 10:20:30 "
        "Tại/ At : Test Shop Mã giao dịch/ Approval code : A1B2C3 Để được hỗ trợ")
OWN = frozenset({bidv.fingerprint("fixture", "1111xx2222")})
OTHER_CARD = frozenset({bidv.fingerprint("fixture", "9999xx8888")})


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "pay+bank@example.test")


def row(project="itstep", account="fixture", sender=SENDER, subject=CARD, extra=None):
    return {"id": 7, "at": AT, "account": account, "source": "gmail", "project": project, "triage": {},
            "content": BODY, "meta": {"subject": subject, "from": sender, **(extra or {})}}


async def _event(key, project="itstep", account="fixture", sender=SENDER, subject=CARD, extra=None, body=BODY):
    async with get_session() as db:
        item = E(source="gmail", account=account, source_event_id=key, project=project, occurred_at=AT,
                 triage_status="done", content_text=body,
                 metadata_={"subject": subject, "from": sender, **(extra or {})})
        db.add(item)
        await db.flush()
        return item.id


async def _read():
    async with get_session() as db:
        return {r.id for r in await db.execute(select(E.id).where(*letter_query._candidate_permitted()))}


def test_subject_pattern_agrees_with_the_parser():
    for subject in (CARD, WITHIN, "Interbank transfer receipt", "BIDV - THÔNG BÁO HOÀN TRẢ GIAO DỊCH THẺ THÀNH CÔNG",
                    "BIDV - THÔNG BÁO HỦY GIAO DỊCH THẺ KHÔNG THÀNH CÔNG", "BIDV: " + CARD, "Re: " + WITHIN, "Receipt"):
        parsed = bool(bidv.TRANSFER.fullmatch(subject.strip()) or bidv.CARD.fullmatch(subject.strip()))
        assert bool(re.search(bidv.SUBJECT, subject)) == parsed, subject


def test_confirmed_own_account_is_read_whatever_project_triage_gave():
    for project in ("itstep", "veranda", "other", "personal"):
        found = letter_extract.extract(row(project), set(), OWN)
        assert [(i["amount"], i["payer"], i["account_owner"]) for i in found] == [("250000", "self", "self")]


def test_same_letter_has_the_same_key_and_proof_after_the_project_is_fixed():
    wrong, fixed = (letter_extract.extract(row(p), set(), OWN) for p in ("itstep", "personal"))
    assert wrong == fixed and wrong[0]["proof"]


def test_unconfirmed_or_foreign_account_stays_hidden_under_a_wrong_project():
    assert letter_extract.extract(row("itstep"), set(), frozenset()) == []
    assert letter_extract.extract(row("itstep"), set(), OTHER_CARD) == []
    assert letter_extract.extract(row("itstep", account="fixture"), set(), frozenset({bidv.fingerprint("other", "1111xx2222")})) == []


@pytest.mark.parametrize("sender", ["BIDV <care@bidv.com.vn.example>", "care@mail.bidv.com.vn", "care@example.test"])
def test_not_the_official_sender_never_passes(sender):
    assert letter_extract.extract(row("itstep", sender=sender), set(), OWN) == []


def test_excluded_mail_and_other_accounts_are_not_read():
    assert letter_extract.extract(row("itstep", extra={"to": "pay+bank@example.test"}), set(), OWN) == []
    assert letter_extract.extract(row("itstep", account="work@example.test"), set(), OWN) == []


@pytest.mark.asyncio
async def test_query_takes_only_exact_bank_notices_of_allowed_accounts(sqlite_db):
    good = await _event("good")
    uppercase = await _event("again", sender="<care@BIDV.COM.VN>")
    ids = {
        "lookalike": await _event("lookalike", sender="BIDV <care@bidv.com.vn.example>"),
        "template": await _event("template", subject="Special offer"),
        "stranger": await _event("stranger", account="work@example.test"),
        "excluded": await _event("excluded", extra={"cc": "pay+bank@example.test"}),
        "plain": await _event("plain", sender="shop@example.test", subject="Receipt"),
    }
    found = await _read()
    assert {good, uppercase} <= found and not found & set(ids.values())
    assert len(found) == 2


@pytest.mark.asyncio
async def test_personal_letters_keep_reading_and_rereading_changes_nothing(sqlite_db):
    mine = await _event("mine", project="personal", sender="shop@example.test", subject="Receipt")
    bank = await _event("bank")
    first = await _read()
    again = await _read()
    async with get_session() as db:  # reading never writes: no new rows, projects stay as triage left them
        projects = {r.id: r.project for r in await db.execute(select(E.id, E.project))}
    assert first == again == {mine, bank} and projects == {mine: "personal", bank: "itstep"}


@pytest.mark.parametrize("project", ["itstep", "other"])
def test_cross_project_bank_proof_cannot_authorize_other_amounts_or_attachment(project):
    r = row(project)
    r["content"] += "\nAmount paid: USD 99.00"
    r["extra"] = {"attachments": [{"text": "Receipt number 12345\nYou paid 35 USD on January 3, 2026"}]}
    got = letter_extract.extract(r, set(), OWN)
    original = letter_extract.extract(row(project), set(), OWN)
    assert len(got) == len(original) == 1
    assert (got[0]["id"], got[0]["proof"], got[0]["account_key"]) == (
        original[0]["id"], original[0]["proof"], original[0]["account_key"])
    assert got[0]["amount"] == "250000"
    assert "35 usd" not in got[0]["letter"]


def test_actual_work_signal_outgoing_and_sensitive_text_still_excluded():
    for extra in ({"direction": "sent"}, {"from_me": True}, {"to": "itstep@example.test"},
                  {"account_owner": "other"}, {"payer": "other"}):
        assert letter_extract.extract(row("itstep", extra=extra), set(), OWN) == []
    r = row("itstep")
    r["content"] += " IT STEP payment"
    assert letter_extract.extract(r, set(), OWN) == []
    r = row("itstep")
    r["content"] += " OTP 123"
    assert letter_extract.extract(r, set(), OWN) == []
    r = row("itstep")
    r["content"] += " Paid by someone else"
    assert letter_extract.extract(r, set(), OWN) == []


@pytest.mark.asyncio
async def test_unconfirmed_cross_project_gap_does_not_change_personal_coverage(sqlite_db):
    async with get_session() as db:
        for project in ("itstep", "personal"):
            db.add(E(source="gmail", account="fixture", source_event_id=project, project=project,
                     occurred_at=AT, triage_status="pending", content_text="Receipt awaiting processing",
                     metadata_={"subject": WITHIN, "from": SENDER}))
    counts = await budget_agent.BudgetAgent._gaps(datetime(2026, 1, 1), datetime(2026, 2, 1))
    assert counts == [("gmail", "pending", 1)]



@pytest.mark.asyncio
async def test_real_budget_read_proposes_only_owned_operation_without_posting(sqlite_db):
    seed = await _event("owner-confirmation", project="personal",
                        body=BODY.replace("250,000", "20,000").replace("A1B2C3", "D4E5F6"))
    async with client(console_app()) as web:
        response = await web.post(f"/console/api/finance/evt-{seed}-0", json={
            "rev": 0, "kind": "expense", "currency": "VND", "day": "2026-01-03",
            "title": "Synthetic receipt", "amount": "20000", "payer": "self", "account_owner": "self"})
        assert response.status_code == 200, response.text
    bank = await _event("misprojected")
    await _event("unconfirmed", body=BODY.replace("1111xx2222", "9999xx8888"))
    page = await budget_agent.BudgetAgent.review("2026-01")
    assert [(item["id"], item["amount"], item["account_owner"]) for item in page["items"]] == [
        (f"evt-{bank}-0", "250000", "self")]
    assert len(await st.rows(ledger.STORE)) == 1
    assert "account_key" not in str(page) and "1111xx2222" not in str(page)
