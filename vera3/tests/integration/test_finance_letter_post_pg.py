"""Проверка на временном PostgreSQL, все данные вымышлены."""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from unittest.mock import AsyncMock

import pytest
from dashboard.console.finance import bidv, ledger, letter_post
from dashboard.console.studio_team import state as st
from test_finance_tables_pg import _migrated, _parity_ok
from vera_shared.db.engine import close_engine, get_session
from vera_shared.db.models import EventRow


async def _letter(code: str, received: datetime) -> None:
    body = ("Card Number : 1111xx1234 Transaction type : Retail Original amount : 250,000 VND "
            f"Time : 05/01/2026 10:20:30 Tại/ At : Example Store Mã giao dịch/ Approval code : {code}")
    async with get_session() as db:
        db.add(EventRow(source="gmail", account="fixture", source_event_id=code, project="personal",
                        occurred_at=datetime(2026, 1, 5, 5), received_at=received, triage_status="done",
                        content_text=body, metadata_={"subject": "BIDV - THÔNG BÁO GIAO DỊCH THẺ THÀNH CÔNG",
                                                      "from": "<example@bidv.com.vn>"}))


@pytest.mark.asyncio
async def test_only_new_mail_reaches_the_mirrored_journal_once(pg_schema_reset, monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(letter_post.repo, "work_chats", AsyncMock(return_value=set()))
    monkeypatch.setattr(letter_post, "_now", lambda: datetime(2026, 1, 5, 4))
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 10))
    conn = await _migrated(pg_schema_reset)
    try:
        record = ledger.Record(rev=0, day="2026-01-02", amount="1", currency="VND", kind="expense", title="Test", account="BIDV")
        await st.edit(ledger.STORE, "own", 0, {**record.clean(), "account_key": bidv.fingerprint("fixture", "1111xx1234")})
        await _letter("OLD01", datetime(2026, 1, 5, 3))
        assert await letter_post.tick() == 0
        before = await st.require(ledger.STORE, "own")
        await _letter("NEW01", datetime(2026, 1, 5, 6))
        assert sum(await asyncio.gather(letter_post.tick(), letter_post.tick())) == 1
        assert await letter_post.tick() == 0
        assert await st.require(ledger.STORE, "own") == before
        [auto] = [r for r in await st.rows(ledger.STORE) if r.get("by") == "bank"]
        assert (auto["bank_code"], auto["account_owner"], auto["rev"]) == ("NEW01", "self", 1)
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()
