"""Личные финансы в пульте. Все суммы и сообщения в тестах синтетические."""
from __future__ import annotations

from datetime import date, datetime
from uuid import uuid4

import pytest
from console_kit import client, console_app
from dashboard.console import studio_broker
from dashboard.console.finance import ledger
from fastapi import HTTPException
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

URL = "/console/api/finance"
MONTH = "?month=2026-01"
pytestmark = pytest.mark.asyncio


def entry(kind="expense", amount="10.10", **extra):
    return {"kind": kind, "amount": amount, "title": "Учёт", "day": "2026-01-03", "account": "Банк",
            "currency": "USD", "rev": 0, **extra}


async def write(c, item, key=None):
    res = await c.post(f"{URL}/{key or uuid4()}", json=item)
    assert res.status_code == 200, res.text
    return res.json()


async def test_access_required_and_manual_edit_revision(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(URL)).status_code == 401
        assert (await c.get(URL + "/suggestions")).status_code == 401
        assert (await c.get(URL + "/broker")).status_code == 401
        assert (await c.post(f"{URL}/{uuid4()}", json=entry())).status_code == 401
    async with client(app) as c:
        url = f"{URL}/{uuid4()}"
        assert (await c.post(url, json=entry(), headers={"origin": "https://bad.invalid"})).status_code == 403
        assert (await c.get(URL + "?month=2026-13")).status_code == 422
        assert (await c.post(url, json=entry(amount="-1"))).status_code == 422
        assert (await c.post(url, json=entry(amount="NaN"))).status_code == 422
        assert (await c.post(url, json=entry(day="2099-10-01"))).status_code == 422
        assert (await c.post(url, json=entry(kind="transfer", target="Банк"))).status_code == 422
        row = await write(c, entry(title="оплата token=sensitivetest123"))
        assert "sensitivetest" not in row["title"]
        row = await write(c, entry(amount="0.20", rev=1), row["id"])
        assert row["rev"] == 2
        assert (await c.post(f"{URL}/{row['id']}", json=entry(rev=1))).status_code == 409
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["expense"] == "0.20"
        await write(c, entry(rev=2, archived=True), row["id"])
        page = (await c.get(URL + MONTH)).json()
        assert page["summaries"] == {} and page["archived"][0]["rev"] == 3


async def test_currency_transfers_budgets_and_settlement(sqlite_db):
    async with client(console_app()) as c:
        await write(c, entry("opening", "100", day="2025-12-31"))
        await write(c, entry("transfer", "20", target="Кошелёк"))
        await write(c, entry("transfer", "15", target="Банк", target_currency="VND", target_amount="300000"))
        await write(c, entry("expense", "0.10", category="Дом"))
        await write(c, entry("income", "2"))
        await write(c, entry("bill", "0.20", category="дом", day="2025-12-10", settled="2026-01-02"))
        await write(c, entry("payable", "50", settled="2026-01-03"))
        await write(c, entry("receivable", "25", day="2026-02-02"))
        await write(c, entry("budget", "200", category="Дом"))
        assert (await c.post(f"{URL}/{uuid4()}", json=entry("budget", "200", category="дом"))).status_code == 409
        page = (await c.get(URL + MONTH)).json()
        stat = page["summaries"]["USD"]
        assert stat["income"] == "2" and stat["expense"] == "0.30" and stat["net"] == "1.70"
        assert stat["payable"] == "50" and stat["transfer"] == "35"
        assert {x["account"]: x["balance"] for x in stat["accounts"]} == {"Банк": "16.70", "Кошелёк": "20"}
        assert page["summaries"]["VND"]["accounts"][0]["balance"] == "300000"
        assert len(page["pending"]) == 1 and page["pending"][0]["amount"] == "25"
        assert next(r["spent"] for r in page["items"] if r["kind"] == "budget") == "0.30"


async def test_review_source_without_automatic_posting_or_work(sqlite_db):
    async with get_session() as db:
        for pos, (text, project) in enumerate([
            ("Оплата получена. Зачислено 1.200.000 ₫. Остаток 5.000.000 ₫", "personal"),
            ("Оплачено 250 USD", "itstep"),
            ("IT STEP оплатил $420", "other"),
            ("Списано 100 руб. Код подтверждения 1234", "personal"),
            ("Receipt: charged $12.34, card 4111 1111 1111 1111", "personal"),
            ("Purchase €20 declined", "personal"),
            ("Мне должны 5 000 RUB", "personal"),
            ("Оплатить до 15 января 1200 EUR", "personal"),
        ]):
            db.add(EventRow(source="gmail", source_event_id=str(pos), project=project,
                            content_text=text, occurred_at=datetime(2025, 12, 31, 18), triage_status="done"))
    async with client(console_app()) as c:
        url = URL + "/suggestions" + MONTH
        rows = (await c.get(url)).json()["items"]
        assert {(r["kind"], r["amount"], r["currency"]) for r in rows} == {
            ("income", "1200000", "VND"), ("expense", "12.34", "USD"),
            ("receivable", "5000", "RUB"), ("bill", "1200", "EUR")}
        assert "4111" not in str(rows)
        assert all(r["day"] == "2026-01-01" for r in rows)
        assert not (await c.get(URL + MONTH)).json()["items"]
        key = rows[0]["id"]
        x = await write(c, entry(), key)
        assert x["source"] == "Почта · Gmail"
        assert (await c.post(f"{URL}/{key}", json=entry())).status_code == 409
        assert (await c.post(f"{URL}/evt-2-0", json=entry())).status_code == 404
        assert len((await c.get(url)).json()["items"]) == len(rows) - 1


async def test_broker_cost_is_separate_and_can_be_unavailable(sqlite_db, monkeypatch):
    async def fake(*, start, end):
        assert (start, end) == (date(2026, 1, 1), date(2026, 2, 1))
        return {"total": {"cost_usd": 0.25, "calls": 20}, "sensitive": "private"}

    async def unavailable(**kwargs):
        raise HTTPException(503, "нет данных")

    monkeypatch.setattr(studio_broker, "usage", fake)
    async with client(console_app()) as c:
        result = (await c.get(URL + "/broker" + MONTH)).json()
        assert result["usd"] == "0.25" and "private" not in str(result)
        assert not (await c.get(URL + MONTH)).json()["items"]
        monkeypatch.setattr(studio_broker, "usage", unavailable)
        assert not (await c.get(URL + "/broker" + MONTH)).json()["available"]
        assert not (await c.get(URL + "/broker?month=2099-01")).json()["available"]
    assert ledger.period("2024-02")[1] == date(2024, 3, 1)


async def test_full_month_pages_and_multiple_proposal_positions(sqlite_db):
    async with get_session() as db:
        db.add_all(EventRow(source="gmail", source_event_id=str(i), project="personal",
                            content_text="Списано 12 USD и 5 EUR", triage_status="done",
                            occurred_at=datetime(2026, 1, 1 if i % 2 else 8))
                   for i in range(205))
    async with client(console_app()) as c:
        path = URL + "/suggestions" + MONTH
        first = (await c.get(path)).json()
        second = (await c.get(path + "&before=" + first["next"])).json()
        items = first["items"] + second["items"]
        assert len(items) == len({r["id"] for r in items}) == 410
        assert second["next"] is None
        assert items[0]["day"] == "2026-01-08"
        row = await write(c, entry(currency="EUR", amount="5"), items[1]["id"])
        assert row["id"].endswith("-1")
        assert (await c.post(f"{URL}/evt-1-2", json=entry())).status_code == 404
