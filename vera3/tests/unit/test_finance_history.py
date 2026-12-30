"""Closed synthetic month, no real accounts, transactions, locations or providers."""
from __future__ import annotations

from datetime import datetime

import pytest
from console_kit import client, console_app
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

pytestmark = pytest.mark.asyncio
BASE = "/console/api/finance"
MONTH = "2026-04"
VIEW = BASE + "/history?month=" + MONTH
APPLY = BASE + "/history/apply"
UNDO = BASE + "/history/undo?month=" + MONTH


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')


async def _receipt(key, merchant, amount, kind="Receipt charged", day=3, **meta):
    async with get_session() as db:
        db.add(EventRow(source="gmail", account="fixture", source_event_id=key, project="personal",
                        occurred_at=datetime(2026, 4, day, 8), triage_status="done",
                        content_text=f"{kind} {amount} USD", metadata_={
                            "merchant_id": merchant, "transaction_id": key, "merchant_name": "Один бренд",
                            "payer": "self", "account_owner": "self",
                            "from": "Shop <pay@shop.example>", **meta}))


def _choice(view, rows, **options):
    return {"rev": view["rev"], "selection": {r["id"]: r["stamp"] for r in rows},
            "name": "Книги", "category": "Чтение", "month": MONTH, **options}


async def test_review_group_keeps_ids_rule_and_undo(sqlite_db):
    await _receipt("op-100", "one", "11")
    await _receipt("op-101", "one", "13")
    await _receipt("op-102", "two", "12")
    await _receipt("op-103", "one", "9", "Refund")
    await _receipt("op-104", "one", "21", "Payment received")
    await _receipt("op-105", "one", "22", "Receipt charged", transaction_id="op-104")
    async with client(console_app()) as c:
        view = (await c.get(VIEW)).json()
        by_amount = {r["amount"]: r for r in view["items"]}
        assert len(by_amount) == 6
        rows = [by_amount["11"], by_amount["13"]]
        assert rows[0]["group"] == rows[1]["group"] != by_amount["12"]["group"]
        assert len({r["group"] for r in by_amount.values()}) == 4
        assert not (await c.get(BASE + "?month=" + MONTH)).json()["items"]
        assert (await c.post(APPLY, json=_choice(view, rows))).status_code == 422
        payload = _choice(view, rows, confirm_payments=True, remember=True)
        assert (await c.post(APPLY, json=payload, headers={"origin": "https://invalid.example"})).status_code == 403
        assert (await c.post(APPLY, json=payload)).status_code == 200
        assert (await c.post(APPLY, json=payload)).status_code == 409
        ledger = (await c.get(BASE + "?month=" + MONTH)).json()
        assert {r["id"] for r in ledger["items"]} == {r["id"] for r in rows}
        assert ledger["summaries"]["USD"]["expense"] == "24"
        after = (await c.get(VIEW)).json()
        assert sum(r["posted"] for r in after["items"]) == 2 and after["can_undo"]
        later = next(r for r in after["items"] if r["amount"] == "22")
        assert later["rule"]["category"] == "Чтение" and not later["posted"]
        assert not any(r["rule"] for r in after["items"] if r["amount"] in ("9", "12", "21"))
        assert (await c.post(UNDO, json={"rev": 1})).status_code == 200
        assert (await c.post(UNDO, json={"rev": 1})).status_code == 409
        assert not (await c.get(BASE + "?month=" + MONTH)).json()["items"]
        reverted = (await c.get(VIEW)).json()
        assert not any(r["posted"] or r["rule"] for r in reverted["items"])
        retry = _choice(reverted, [r for r in reverted["items"] if r["amount"] in ("11", "13")],
                        confirm_payments=True)
        assert (await c.post(APPLY, json=retry)).status_code == 200
        assert (await c.get(BASE + "?month=" + MONTH)).json()["summaries"]["USD"]["expense"] == "24"


async def test_payment_gateway_payer_and_scope_boundaries(sqlite_db, monkeypatch):
    await _receipt("op-201", "gateway", "11", is_aggregator=True)
    await _receipt("op-202", "gateway", "12", payment_gateway=True, submerchant_id="shop-a")
    await _receipt("op-203", "gateway", "13", payment_gateway=True, submerchant_id="shop-b")
    await _receipt("op-204", "shop", "14", payer="other")
    await _receipt("op-205", "shop", "15", account_owner="unknown")
    await _receipt("op-206", "shop", "16", mixed_merchant=True)
    await _receipt("op-207", "shop", "17", "Payment due")
    await _receipt("op-208", "shop", "18", "Transfer between own accounts")
    await _receipt("op-209", "shop", "19")
    await _receipt("op-210", "shop", "19")
    async with client(console_app()) as c:
        view = (await c.get(VIEW)).json()
        safe = [r for r in view["items"] if not r["reason"]]
        assert {r["amount"] for r in safe} == {"12", "13", "15"}  # неизвестный счёт считается, чужой нет
        assert len({r["group"] for r in safe}) == 3
        assert (await c.post(APPLY, json=_choice(view, safe, confirm_payments=True))).status_code == 422
        assert (await c.post(APPLY, json=_choice(view, view["items"], confirm_payments=True))).status_code == 422
        blocked = next(r for r in view["items"] if r["amount"] == "16")
        assert (await c.post(APPLY, json=_choice(view, [blocked], confirm_payments=True))).status_code == 422
        monkeypatch.delenv("VERA_FINANCE_SOURCES")
        empty = (await c.get(VIEW)).json()
        assert not empty["enabled"] and not empty["items"]
        assert (await c.post(APPLY, json=_choice(view, safe, action="join", confirm_payments=True))).status_code == 409


async def test_aliases_individual_exceptions_and_future_confirmation(sqlite_db):
    await _receipt("op-301", "one", "7")
    await _receipt("op-302", "two", "8")
    async with client(console_app()) as c:
        view = (await c.get(VIEW)).json()
        payload = _choice(view, view["items"], action="join", confirm_payments=True, remember=True)
        assert (await c.post(APPLY, json=payload)).status_code == 200
        await _receipt("op-303", "two", "15", receipt_category="Здоровье")
        await _receipt("op-304", "one", "14")
        view = (await c.get(VIEW)).json()
        a, b = (r for r in view["items"] if r["posted"])
        assert a["group"] == b["group"] and a["alias"] and b["alias"]
        special = next(r for r in view["items"] if r["amount"] == "15")
        assert special["reason"] and special["category"] == "Здоровье"
        suggestions = (await c.get(BASE + "/suggestions?month=" + MONTH)).json()["items"]
        nxt = next(r for r in suggestions if r["amount"] == "14")
        assert nxt["category"] == "Чтение" and nxt["rule"]["name"] == "Книги"
        entry = {k: nxt[k] for k in ("title", "rev", "payer", "account_owner", "kind", "currency", "amount", "day")}
        saved = (await c.post(BASE + "/" + nxt["id"], json=entry)).json()
        assert saved["category"] == "Чтение" and saved["applied_rule"] == "Книги"
        split = _choice(view, [a], action="split", category="Подарки")
        assert (await c.post(APPLY, json=split)).status_code == 200
        view = (await c.get(VIEW)).json()
        assert len({r["group"] for r in view["items"] if r["posted"]}) == 2
        row = next(r for r in view["items"] if r["id"] == b["id"])
        adjust = _choice(view, [row], action="except", category="Дом")
        assert (await c.post(APPLY, json=adjust)).status_code == 200
        view = (await c.get(VIEW)).json()
        assert next(r for r in view["items"] if r["id"] == b["id"])["reason"]
        assert (await c.post(UNDO, json={"rev": view["rev"]})).status_code == 200
        assert (await c.get(BASE + "?month=" + MONTH)).json()["summaries"]["USD"]["expense"] == "29"


async def test_owner_code_for_missing_merchant_and_forget(sqlite_db):
    await _receipt("op-401", None, "23")
    await _receipt("op-402", None, "26")
    async with client(console_app()) as c:
        view = (await c.get(VIEW)).json()
        assert all(r["reason"] for r in view["items"])
        for row in view["items"]:
            entry = {k: row[k] for k in ("payer", "account_owner", "kind", "amount", "day", "currency")}
            entry.update(rev=0, title="Лавка", recipient_code="fixture-alias")
            result = await c.post(BASE + "/" + row["id"], json=entry)
            assert result.status_code == 200 and "fixture-alias" not in result.text
        view = (await c.get(VIEW)).json()
        assert len({r["group"] for r in view["items"]}) == 1
        assert not any(r["reason"] for r in view["items"])
        assert (await c.post(APPLY, json=_choice(view, view["items"], remember=True))).status_code == 200
        after = (await c.get(VIEW)).json()
        assert all(r["rule"] for r in after["items"])
        key = after["items"][0]["id"]
        url = BASE + "/history/forget/" + key + "?month=" + MONTH
        assert (await c.post(url, json={"rev": 1})).status_code == 200
        assert (await c.post(url, json={"rev": 1})).status_code == 409
        assert not any(r["rule"] for r in (await c.get(VIEW)).json()["items"])
        assert (await c.post(UNDO, json={"rev": 2})).status_code == 200
        assert all(r["rule"] for r in (await c.get(VIEW)).json()["items"])
        assert (await c.get(BASE + "?month=" + MONTH)).json()["summaries"]["USD"]["expense"] == "49"


async def test_month_history_private_and_conflicting_edit(sqlite_db):
    await _receipt("op-501", "one", "31")
    await _receipt("op-502", "one", "32")
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get(VIEW)).status_code == 401
        assert (await c.post(UNDO, json={"rev": 1})).status_code == 401
    async with client(console_app()) as c:
        view = (await c.get(VIEW)).json()
        rows = view["items"]
        payload = _choice(view, rows, confirm_payments=True)
        stale = {**payload, "selection": {rows[0]["id"]: "wrong"}}
        assert (await c.post(APPLY, json=stale)).status_code == 409
        assert (await c.post(APPLY, json=payload)).status_code == 200
        item = rows[-1]
        entry = {k: item[k] for k in ("payer", "account_owner", "kind", "amount", "day", "currency")}
        entry.update(rev=1, title="Правка", category="После сверки")
        assert (await c.post(BASE + "/" + item["id"], json=entry)).status_code == 200
        assert (await c.post(UNDO, json={"rev": 1})).status_code == 409
        page = (await c.get(BASE + "?month=" + MONTH)).json()
        assert page["summaries"]["USD"]["expense"] == "63"
        assert {r["title"] for r in page["items"]} == {"Правка", "Книги"}


async def test_protected_categories_mask_and_explicit_rule_conflicts(sqlite_db):
    from dashboard.console.finance import history, letter_decisions, letter_read
    from fastapi import HTTPException

    await _receipt("op-601", None, "4", counterparty_verified=True, counterparty_mask="shop-mask")
    await _receipt("op-602", None, "5", counterparty_verified=True, counterparty_mask="shop-mask")
    await _receipt("op-603", "independent", "6")
    await _receipt("op-604", "shared", "7", merchant_name="Stripe")
    await _receipt("op-605", "specific", "8", receipt_category="Выбор чека")
    await _receipt("op-606", "multi", "9", receipt_category="Аптека")
    await _receipt("op-607", "multi", "10", receipt_category="Страховка")
    view = await history.history_preview(MONTH)
    rows = {r["amount"]: r for r in view["items"]}
    assert rows["4"]["group"] == rows["5"]["group"] and not rows["5"]["reason"]
    assert rows["7"]["reason"] and rows["9"]["reason"] and rows["10"]["reason"]
    assert rows["8"]["category"] == "Выбор чека"
    for amount, action in (("8", "classify"), ("6", "join"), ("6", "split"), ("6", "except")):
        with pytest.raises(HTTPException) as exc:
            await history.apply_history(history.HistoryChoice(**_choice(
                view, [rows[amount]], action=action, confirm_payments=True)))
        assert exc.value.status_code == 422
    for amount, category in (("4", "Дом"), ("6", "Транспорт")):
        chosen = [next(r for r in view["items"] if r["amount"] == amount)]
        await history.apply_history(history.HistoryChoice(**_choice(
            view, chosen, category=category, confirm_payments=True, remember=True)))
        view = await history.history_preview(MONTH)
    selected = [r for r in view["items"] if r["posted"]]
    with pytest.raises(HTTPException) as conflict:
        await history.apply_history(history.HistoryChoice(**_choice(view, selected, action="join")))
    assert conflict.value.status_code == 409
    await history.forget_rule(MONTH, view["rev"], selected[0]["id"])
    updated = await history.history_preview(MONTH)
    with pytest.raises(HTTPException) as inherited:
        await history.apply_history(history.HistoryChoice(**_choice(
            updated, [r for r in updated["items"] if r["posted"]], action="join")))
    assert inherited.value.status_code == 409 and "Подтвердите" in inherited.value.detail
    await history.undo_history(MONTH, view["rev"] + 1)
    assert all(r["rule"] for r in (await history.history_preview(MONTH))["items"] if r["posted"])
    original = await letter_read.proposal(rows["4"]["id"])
    assert original["merchant"]["id"] and "shop-mask" not in str(original)
    next_item = await letter_read.proposal(rows["6"]["id"])
    next_item["payer"] = "other"
    letter_decisions.merge_evidence(original, next_item)
    assert original["payer"] == "unknown" and original["merchant"]["mixed"]
    assert not letter_decisions.rule_for(original, original, {})


async def test_reimport_after_owner_code_preserves_one_operation_and_isolates_rule(sqlite_db):
    await _receipt("op-00701", None, "27")
    async with client(console_app()) as c:
        before = (await c.get(VIEW)).json()
        row, = before["items"]
        assert row["reason"] and not row["key"]
        entry = {k: row[k] for k in ("payer", "account_owner", "kind", "amount", "day", "currency")}
        entry.update(rev=0, title="Тетради", recipient_code="local-code")
        assert (await c.post(BASE + "/" + row["id"], json=entry)).status_code == 200
        view = (await c.get(VIEW)).json()
        assert (await c.post(APPLY, json=_choice(view, view["items"], remember=True))).status_code == 200
        # The provider can enrich the original event, then send another notification for the same payment.
        async with get_session() as db:
            event = await db.scalar(select(EventRow).where(EventRow.source_event_id == "op-00701"))
            event.metadata_ = {**event.metadata_, "merchant_id": "stable-id"}
        await _receipt("op-00702", "stable-id", "27", transaction_id="op-00701")
        await _receipt("op-00703", "stable-id", "28")
        await _receipt("op-00704", "different-id", "29")
        await _receipt("op-00705", None, "30")
        for _ in range(2):
            after = (await c.get(VIEW)).json()
            assert len(after["items"]) == 4
            posted, = (r for r in after["items"] if r["posted"])
            assert posted["id"] == row["id"] and posted["rule"]["name"] == "Книги"
            assert posted["key"] == view["items"][0]["key"]
            pending = (await c.get(BASE + "/suggestions?month=" + MONTH)).json()["items"]
            assert {r["amount"] for r in pending} == {"28", "29", "30"}
            assert not any(r.get("rule") for r in pending)
            dashboard = (await c.get(BASE + "?month=" + MONTH)).json()
            assert len(dashboard["items"]) == 1 and dashboard["summaries"]["USD"]["expense"] == "27"
        # Linking the enriched ID is an explicit decision. Removing the manual code cannot copy its rule.
        entry.update(rev=2, recipient_code="", remove_link=True, category="Чтение")
        assert (await c.post(BASE + "/" + row["id"], json=entry)).status_code == 200
        updated = (await c.get(VIEW)).json()
        keyed = {r["amount"]: r for r in updated["items"]}
        assert keyed["27"]["key"] == keyed["28"]["key"] != keyed["29"]["key"]
        assert not any(r["rule"] for r in updated["items"])
        assert keyed["30"]["reason"] and not keyed["30"]["key"]


async def test_posted_payment_does_not_require_confirmation_without_recipient_key(sqlite_db):
    await _receipt("op-901", None, "27")
    async with client(console_app()) as c:
        before = (await c.get(VIEW)).json()
        row, = before["items"]
        assert row["confirmation_required"] and row["reason"]
        entry = {k: row[k] for k in ("payer", "account_owner", "kind", "amount", "day", "currency")}
        entry.update(rev=0, title="Тетради", category="Чтение", account="Test")
        assert (await c.post(BASE + "/" + row["id"], json=entry)).status_code == 200
        after = (await c.get(VIEW)).json()
        posted, = after["items"]
        assert posted["posted"] and not posted["confirmation_required"]
        # Rule eligibility is unchanged, even though payment was confirmed.
        assert posted["reason"] and not posted["key"]
        assert (await c.post(APPLY, json=_choice(after, [posted], remember=True))).status_code == 422
        assert not (await c.get(BASE + "/suggestions?month=" + MONTH)).json()["items"]
