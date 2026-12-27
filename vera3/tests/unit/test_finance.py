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


@pytest.fixture(autouse=True)
def finance_scope(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')


def entry(kind="expense", amount="10.10", **extra):
    return {"kind": kind, "amount": amount, "title": "Учёт", "day": "2026-01-03", "account": "Банк",
            "currency": "USD", "rev": 0, "payer": "self", "account_owner": "self", **extra}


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
        row = await write(c, entry(title="".join(('оплата token=', 'sensitiv', 'etest123'))))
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
            db.add(EventRow(source="gmail", account="fixture", source_event_id=str(pos), project=project,
                            content_text=text, occurred_at=datetime(2025, 12, 31, 18), triage_status="done"))
    async with client(console_app()) as c:
        url = URL + "/suggestions" + MONTH
        rows = (await c.get(url)).json()["items"]
        assert {(r["kind"], r["amount"], r["currency"]) for r in rows} == {
            ("income", "1200000", "VND"), ("expense", "12.34", "USD"),
            ("receivable", "5000", "RUB"), ("bill", "1200", "EUR"), ("expense", "20", "EUR")}
        assert any(r["classification"] == "declined" for r in rows)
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
        db.add_all(EventRow(source="gmail", account="fixture", source_event_id=str(i), project="personal",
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
        row = await write(c, entry(currency="EUR", amount="5", separate=True), items[1]["id"])
        assert row["id"].endswith("-1")
        assert (await c.post(f"{URL}/evt-1-2", json=entry())).status_code == 404


async def seed_receipts(rows):
    async with get_session() as db:
        for pos, row in enumerate(rows):
            event = {"source": "gmail", "account": "fixture", "source_event_id": f"receipt-{pos}",
                     "occurred_at": datetime(2026, 1, 3, 2), "project": "personal", "triage_status": "done"}
            db.add(EventRow(**{**event, **row}))


async def test_project_mail_never_enters_finance_even_when_mislabeled_personal(sqlite_db, monkeypatch):
    from dashboard.console.finance import budget_agent, letter_extract, letter_query

    mailbox = "payments+1@example.invalid"
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", mailbox)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", f'[["gmail","fixture"],["gmail","{mailbox}"]]')
    header = f"Other <other@example.invalid>, Desk <{mailbox.upper()}>"
    await seed_receipts([
        {"content_text": "Оплачено 10 USD", "metadata_": {"to": header}},
        {"content_text": "Оплачено 11 USD", "account": mailbox},
        {"content_text": "Оплачено 12 USD", "metadata_": {"from": header}},
        {"content_text": "Оплачено 13 USD", "metadata_": {"cc": header}},
        {"content_text": "Оплачено 14 USD", "metadata_": {"delivered_to": header}, "triage_status": "error"},
        {"content_text": "Оплачено 15 USD", "metadata_": {"to": "payments+10@example.invalid"}},
    ])
    assert letter_extract.extract({"source": "gmail", "account": "fixture", "meta": {"to": header}}, set()) == []
    async with get_session() as db:
        rows = (await db.execute(letter_query.query())).mappings().all()
    assert [row["content"] for row in rows] == ["Оплачено 15 USD"]
    result = await budget_agent.BudgetAgent.review("2026-01")
    assert [item["amount"] for item in result["items"]] == ["15"]
    assert result["coverage"][0]["gaps"] == 0


async def test_budget_agent_exact_scope_and_revocation(sqlite_db, monkeypatch):
    await seed_receipts([
        {"content_text": "Оплачено 10 USD"},
        {"content_text": "Оплачено 17 USD", "account": "unlisted"},
        {"content_text": "Оплачено 19 USD", "account": None},
        {"content_text": "Оплачено 22 USD", "project": "veranda"},
        {"content_text": "Veranda оплачен счёт 33 USD"},
        {"content_text": "Оплачено 29 USD", "project": None},
        {"content_text": "Списано 38 USD", "metadata_": {"direction": "sent"}},
        {"content_text": "Списано 11 USD", "source": "telegram"},
        {"content_text": "К оплате 9 USD", "triage_status": "error"},
        {"content_text": "Списано 25 USD", "metadata_": {"subject": "IT STEP"}},
    ])
    async with client(console_app()) as c:
        url = URL + "/suggestions" + MONTH
        result = (await c.get(url)).json()
        assert [r["amount"] for r in result["items"]] == ["10"]
        assert result["coverage"][0]["latest"] and result["coverage"][0]["gaps"] == 1
        assert "fixture" not in str(result)
        key = result["items"][0]["id"]
        assert (await c.get(URL + "/evidence/" + key)).status_code == 200
        for setting in ("", "null", "{}", '[["gmail","*"]]', '[["gmail","other"]]'):
            monkeypatch.setenv("VERA_FINANCE_SOURCES", setting)
            assert not (await c.get(url)).json()["items"]
            assert (await c.get(URL + "/evidence/" + key)).status_code == 404
            assert (await c.post(f"{URL}/{key}", json=entry())).status_code == 404
        assert not (await c.get(URL + MONTH)).json()["items"]


async def test_budget_agent_receipts_merge_without_losing_equal_payments(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"],["telegram","fixture"]]')
    shop = {"from": "Shop <pay@shop.example>"}
    await seed_receipts([
        {"content_text": "Receipt: charged 15 USD transaction ID A1000000", "metadata_": shop},
        {"content_text": "Receipt: charged  15 USD   transaction ID A1000000", "metadata_": shop},
        {"content_text": "", "metadata_": shop, "content_extra": {"attachments": [
            {"ocr_text": "Receipt: charged 15 USD transaction ID A1000000"}]}},
        {"content_text": "Receipt: charged 15 USD transaction ID B2000000", "metadata_": shop},
        {"content_text": "Списано 15 USD"},
        {"content_text": "Списано 11 USD", "metadata_": {"media_kind": "photo"}},
    ])
    async with client(console_app()) as c:
        url = URL + "/suggestions" + MONTH
        items = (await c.get(url)).json()["items"]
        assert len(items) == 4
        assert "A1000000" not in str(items)
        merged = next(r for r in items if len(r["evidence"]) == 3)
        assert merged["preview"].startswith("Вложение")
        second = next(r for r in items if r["proof"] and r != merged)
        ambiguous = next(r for r in items if not r["proof"] and r["amount"] == "15")
        payment = entry(amount="15", account="Счёт А")
        await write(c, payment, merged["id"])
        replay = await c.post(URL + "/" + merged["evidence"][1], json={**payment, "separate": True})
        assert replay.status_code == 409
        assert (await c.post(URL + "/" + ambiguous["id"], json=payment)).status_code == 409
        await write(c, {**payment, "separate": True}, second["id"])
        stat = (await c.get(URL + MONTH)).json()["summaries"]["USD"]
        assert stat["expense"] == "30" and stat["accounts"][0]["balance"] == "-30"
        assert len((await c.get(url)).json()["items"]) == 2


async def test_budget_agent_statuses_undo_and_protected_origin(sqlite_db):
    await seed_receipts([{"content_text": text} for text in (
        "Payment USD 24 pending", "Purchase declined 90 USD", "Payment due 10 USD monthly",
        "Возврат средств 4 USD", "Перевод между своими счетами 5 USD", "Чужой счёт, списано 11 USD",
        "Receipt charged 16 USD", "Оплатил другой 12 USD",
    )])
    async with client(console_app()) as c:
        url = URL + "/suggestions" + MONTH
        items = {r["amount"]: r for r in (await c.get(url)).json()["items"]}
        assert items["10"]["kind"] == "bill" and items["10"]["monthly_hint"]
        assert items["4"]["kind"] == "refund" and items["5"]["kind"] == "transfer"
        assert items["11"]["account_owner"] == "other" and items["12"]["payer"] == "other"
        for amount, reason in (("24", "hold"), ("90", "declined")):
            assert items[amount]["classification"] == reason
            assert (await c.post(URL + "/" + items[amount]["id"], json=entry())).status_code == 422
        for amount in ("11", "12"):
            item = items[amount]
            await write(c, entry(amount=amount, payer=item["payer"], account_owner=item["account_owner"]), item["id"])
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["expense"] == "0"
        key = items["16"]["id"]
        await write(c, entry("income", "16"), key)
        undo = URL + "/" + key + "/undo"
        assert (await c.post(undo, json={"rev": 1}, headers={"origin": "https://bad.invalid"})).status_code == 403
        assert (await c.post(undo, json={"rev": 1})).status_code == 200
        assert (await c.post(undo, json={"rev": 1})).status_code == 409
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["income"] == "0"
        again = next(r for r in (await c.get(url)).json()["items"] if r["id"] == key)
        assert again["rev"] == 2
        await write(c, entry(amount="16", rev=2), key)
        await write(c, entry("refund", "4"), items["4"]["id"])
        await write(c, entry("budget", "40"))
        stat = (await c.get(URL + MONTH)).json()["summaries"]["USD"]
        assert stat["expense"] == "12" and stat["left"] == "28"
        assert stat["months"][-1]["expense"] == stat["days"][0]["expense"] == stat["categories"][0]["amount"] == "12"


async def test_recurring_deadlines_are_not_postings(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 3, 20))
    async with client(console_app()) as c:
        plan = entry("bill", "25", day="2026-01-31", repeat="monthly")
        row = await write(c, plan)
        page = (await c.get(URL + "?month=2026-02")).json()
        assert page["items"][0]["day"] == "2026-02-28"
        assert page["summaries"]["USD"]["expense"] == "0"
        assert any(r["day"] < page["today"] for r in page["pending"])
        paid = {**plan, "rev": 1, "payments": {"2026-01": "2026-02-01"}}
        await write(c, paid, row["id"])
        page = (await c.get(URL + "?month=2026-03")).json()
        assert page["items"][0]["day"] == "2026-03-31"
        assert page["summaries"]["USD"]["accounts"][0]["balance"] == "-25"
        assert page["summaries"]["USD"]["months"][-2]["expense"] == "25"
        assert [r["day"] for r in page["pending"]] == ["2026-02-28", "2026-03-31"]
        assert (await c.post(URL + "/" + row["id"] + "/undo", json={"rev": 2})).status_code == 200
        assert not (await c.get(URL + "?month=2026-03")).json()["summaries"]["USD"]["accounts"]


async def test_source_scope_is_not_a_cartesian_product(sqlite_db, monkeypatch):
    from dashboard.console.finance import letter_extract

    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","one"],["telegram","two"]]')
    await seed_receipts([
        {"source": channel, "account": account, "content_extra": {
            "attachments": [{"text": "Receipt charged 11 USD transaction ID R1230000"}]}}
        for channel in ("gmail", "telegram") for account in ("one", "two")
    ])
    processed = []
    original = letter_extract.extract

    def trace(row, chats, own, **kwargs):
        processed.append((row["source"], row["account"]))
        return original(row, chats, own, **kwargs)

    monkeypatch.setattr(letter_extract, "extract", trace)
    async with client(console_app()) as c:
        response = (await c.get(URL + "/suggestions" + MONTH)).json()
        assert sorted(processed) == [("gmail", "one"), ("telegram", "two")]
        assert len(response["items"]) == 2  # один номер у почты и Telegram не доказывает одну оплату
        assert [i["possible_duplicate"] for i in response["items"]] == [False, True]
        processed.clear()
        monkeypatch.delenv("VERA_FINANCE_SOURCES")
        assert (await c.get(URL + "/suggestions" + MONTH)).json()["items"] == []
        assert not processed


async def test_coverage_counts_each_gap_once_and_respects_ready_attachments(sqlite_db):
    await seed_receipts([
        {"content_text": "Receipt", "content_extra": {"attachments": [{"ocr_text": "Receipt charged 12 USD"}]}},
        {"content_text": "Invoice", "content_extra": {"attachments": [{"text": "Payment due 7 USD"}]}},
        {"content_text": "Receipt", "content_extra": {"attachments": [{"media_kind": "image"}]}},
        {"content_text": "Payment", "triage_status": "error"},
        {"content_text": "Receipt charged 9 USD", "triage_status": "pending"},
        {"content_text": "Payment", "account": "other"},
        {"content_text": "Payment", "occurred_at": datetime(2025, 12, 1)},
    ])
    async with client(console_app()) as c:
        result = (await c.get(URL + "/suggestions" + MONTH)).json()
        assert len(result["items"]) == 2
        coverage, = result["coverage"]
        assert coverage["unfinished"] == 2 and coverage["missing_amount"] == 1
        assert coverage["gaps"] == 3 and coverage["latest"]
        assert not (await c.get(URL + MONTH)).json()["items"]
