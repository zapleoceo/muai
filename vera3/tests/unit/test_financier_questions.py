"""Вопросы Финансиста с операциями: полный текст, личный контур, что ещё можно объяснить."""
import pytest
import pytest_asyncio
from dashboard.console.finance import scope
from dashboard.console.financier import api, suggestions
from financier_support import create_tables
from sqlalchemy import text
from test_finance_feed import REFS, ROWS, seed

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def ledger(sqlite_db, monkeypatch):
    async def refs():
        return REFS

    monkeypatch.setattr(scope, "confirmed_refs", refs)
    await seed(sqlite_db, ROWS)
    return sqlite_db


async def test_unknown_storage_is_not_an_empty_list(ledger):
    assert await api.get_questions() == {"items": [], "available": False}


async def test_every_named_operation_is_shown_once_with_its_state(ledger):
    await create_tables()
    long = "Что это за операции? " + "очень длинный текст " * 100
    await suggestions.suggest("question", "text:a", {"question": long, "tx_ids": [2, 3, 5]})
    await suggestions.suggest("question", "4", {"question": "А это?", "similar": {"tx_ids": [4, 8]}}, tx_id=4)
    await suggestions.suggest("event_link", "8:77", {"excerpt": "Чек"}, tx_id=8, target_id=77)
    found = await api.get_questions()
    assert found["available"]
    link, other, group = found["items"]
    assert group["text"] == long
    assert [(tx["id"], tx["open"]) for tx in group["operations"]] == [(2, True), (3, True)]
    assert group["hidden"] == 1  # чужой счёт: только число
    assert "Чужое" not in str(found)
    assert [tx["id"] for tx in other["operations"]] == [4, 8]
    assert [tx["open"] for tx in link["operations"]] == [False]  # на найденное событие объяснением не отвечают
    assert float(group["operations"][0]["amount"]) == -50 and group["operations"][0]["account"]["name"] == "Моя карта"


async def test_answered_question_leaves_and_partly_answered_stays(ledger):
    await create_tables()
    await suggestions.suggest("question", "text:a", {"question": "Что?", "tx_ids": [2, 3]})

    async def explain(ident):
        async with ledger() as s:
            await s.execute(text("UPDATE fin_transactions SET status='explained', explained_by='owner',"
                                 " explanation='еда' WHERE id=:i"), {"i": ident})
            await s.commit()

    await explain(2)
    (left,) = (await api.get_questions())["items"]
    assert [(tx["id"], tx["open"]) for tx in left["operations"]] == [(2, False), (3, True)]
    await explain(3)
    assert (await api.get_questions())["items"] == []
