"""Выводы Финансиста: говорят о неделе дороже обычной и о риске по плану, молчат при обычной неделе и короткой истории."""
from decimal import Decimal

import pytest
from dashboard.console.financier import insights
from test_finance_irregular import TODAY, history

CALM = {"days": 30, "net_usd": Decimal(5), "overdue": {"items": 0}}


@pytest.fixture
def book(monkeypatch):
    rows = history()

    async def read(**_):
        return {"items": rows}

    async def paid():
        return {}
    monkeypatch.setattr(insights.overview, "read", read)
    monkeypatch.setattr(insights.calendar_links, "paid_links", paid)
    return rows


@pytest.mark.asyncio
async def test_expensive_week_is_named_with_its_operations(sqlite_db, book):
    book[0]["amount"] = "700"
    found, = await insights.weekly(TODAY, CALM)
    assert found["text"] == "Продукты: 700 USD за неделю, обычно 70 USD"
    assert found["facts"] == [f"{book[0]['movement_day']} {book[0]['title']}: 700 USD"]
    assert (found["from"], found["through"]) == ("2026-12-21", "2026-12-27")


@pytest.mark.asyncio
async def test_usual_week_and_short_history_give_no_conclusion(sqlite_db, book):
    assert await insights.weekly(TODAY, CALM) == []
    del book[2:]
    book[0]["amount"] = "700"
    assert await insights.weekly(TODAY, CALM) == []


@pytest.mark.asyncio
async def test_uncategorised_spending_is_reported_as_a_gap(sqlite_db, book):
    book[0]["category"] = ""
    assert [f["kind"] for f in await insights.weekly(TODAY, CALM)] == ["gap"]


def test_plan_risks():
    found = insights.risks({"days": 30, "net_usd": Decimal(-1200), "overdue": {"items": 2}})
    assert [f["text"] for f in found] == ["Просроченных платежей в плане: 2",
                                          "По плану на 30 дней расходы больше поступлений на 1 200 USD"]
    assert insights.risks({**CALM, "net_usd": None}) == []


@pytest.mark.asyncio
async def test_unreadable_spending_is_no_data_and_not_a_failure(sqlite_db, monkeypatch):
    async def broken(**_):
        raise RuntimeError("secret words")
    monkeypatch.setattr(insights.overview, "read", broken)
    assert await insights.weekly(TODAY, CALM) is None
