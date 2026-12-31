"""Одна строка на вопрос, независимо от числа вариантов и позиции на странице."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.finance import feed_api, review_queue, scope
from dashboard.console.financier import card, pair_review
from financier_support import NOW, create_tables
from test_finance import URL
from test_finance_feed import REFS, ROWS, seed
from test_finance_pairs import post

pytestmark = pytest.mark.asyncio


def _pair(key: str, options: int) -> dict:
    return {"id": key, "ref": key, "movement_day": "2026-12-31", "origin": "statement",
            "asks": "pair", "twins": [{"ref": f"{key}-{i}"} for i in range(options)]}


async def test_financier_and_feed_count_questions_not_pair_options(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    await create_tables()
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=set()))
    book = {"items": [_pair("one", 1), _pair("many", 5)]}
    monkeypatch.setattr(review_queue.overview, "read", AsyncMock(return_value=book))
    monkeypatch.setattr(review_queue.bybit_sync, "review", AsyncMock(return_value={"items": []}))
    monkeypatch.setattr(review_queue, "_mark", AsyncMock(side_effect=["initial"] * 3 + ["decided"] * 3))
    for expected in (2, 1):
        rows = await review_queue.read()
        assert rows["count"] == expected
        assert (await feed_api.state())["review"] == expected
        snapshot = await card.financier_card(NOW)
        assert snapshot.queue == snapshot.pair_groups == expected
        assert all(group["decision"] == "owner" for group in snapshot.pair_review)
        book["items"].pop(0)


async def test_feed_page_reports_all_open_rows(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    await seed(sqlite_db, ROWS)
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=REFS))
    first = await feed_api.get_feed(account=0, sign="", status="unknown", before="", limit=1)
    second = await feed_api.get_feed(account=0, sign="", status="unknown", before=first["next"], limit=1)
    assert first["items"][0]["id"] != second["items"][0]["id"]
    assert first["review"] == second["review"] == (await review_queue.read())["count"] == 4


async def test_pair_and_feed_question_on_same_row_count_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_FEED", "on")
    await seed(sqlite_db, ROWS)
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=REFS))
    book = {"items": [{**_pair("one", 1), "txs": [{"id": 2, "status": "unknown"}]}]}
    monkeypatch.setattr(review_queue.overview, "read", AsyncMock(return_value=book))
    monkeypatch.setattr(review_queue.bybit_sync, "review", AsyncMock(return_value={"items": []}))
    assert (await review_queue.read())["count"] == 1


async def test_only_strong_reciprocal_evidence_gets_a_recommendation():
    both = {"amount": "20", "currency": "USD", "kind": "expense", "movement_day": "2026-12-31",
            "bank_code": "same-code", "account_ref": "id:fixture"}
    one = {**both, **_pair("one", 1)}
    two = {**both, "origin": "ledger", "id": "one-0", "twins": [{"ref": "one"}]}
    assert pair_review.assess([one, two])["one"]["decision"] == "same_candidate"
    for change in ({"bank_code": ""}, {"account_ref": "id:other"}, {"conflict": True},
                   {"twins": [{"ref": "one"}, {"ref": "more"}]}, {"pair": {"counted": True}}):
        assert pair_review.assess([one, {**two, **change}])["one"]["decision"] == "owner"


@pytest.mark.parametrize("same", [False, True])
async def test_saved_pair_decision_invalidates_review_count(sqlite_db, monkeypatch, same):
    monkeypatch.setenv("FINANCE_FEED", "on")
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=set()))
    await post("evt-1-0", amount="20", account="Bank", title="Notification", proof="p1")
    await post("charge", amount="20", account="Bank", title="Charge")
    async with client(console_app()) as api:
        assert (await feed_api.state())["review"] == 1
        response = await api.post(URL + "/pairs", json={"pairs": [{"one": "evt-1-0", "two": "charge", "same": same}]})
        assert response.json() == {"saved": 1}
        assert (await feed_api.state())["review"] == 0
