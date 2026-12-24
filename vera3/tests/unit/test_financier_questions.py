"""Вопросы Финансиста с операциями: полный текст, личный контур, что ещё можно объяснить."""
import pytest
import pytest_asyncio
from dashboard.console.finance import scope
from dashboard.console.financier import api, open_questions, suggestions
from fastapi import HTTPException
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
    assert await api.get_questions() == {"items": [], "has_more": False, "available": False}


async def test_every_named_operation_is_shown_once_with_its_state(ledger):
    await create_tables()
    long = "Что это за операции? " + "очень длинный текст " * 100
    await suggestions.suggest("question", "text:a", {"question": long, "tx_ids": [2, 3, 5]})
    await suggestions.suggest("question", "4", {"question": "А это?", "similar": {"tx_ids": [4, 8]}}, tx_id=4)
    await suggestions.suggest("event_link", "8:77", {"excerpt": "Чек"}, tx_id=8, target_id=77)
    found = await api.get_questions()
    assert found["available"]
    link, other, group = found["items"]
    assert group["text"] == open_questions.PARTLY_HIDDEN  # текст писался и о чужой операции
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


@pytest.mark.parametrize(("kind", "field"), [("question", "question"), ("explanation", "explanation"),
                                             ("event_link", "excerpt")])
async def test_nothing_about_a_hidden_operation_leaks_or_is_refused(ledger, kind, field):
    await create_tables()
    await suggestions.suggest(kind, "a", {field: "SENTINEL-TEXT", "note": "SENTINEL-NOTE", "tx_ids": [2, 5]})
    found = await api.get_questions()
    (item,) = found["items"]
    assert "SENTINEL" not in str(found) and item["hidden"] == 1
    with pytest.raises(HTTPException) as refused:
        await api.reject_suggestion(api.Refusal(seen="x"), item["id"])
    assert refused.value.status_code == 409 and "SENTINEL" not in refused.value.detail
    assert await suggestions.count(kind) == 1


async def test_whole_text_of_own_operations_and_a_mark_of_more(ledger, monkeypatch):
    await create_tables()
    long = "Что это за операции? " + "очень длинный текст " * 100
    for n in range(3):
        await suggestions.suggest("question", f"text:{n}", {"question": long, "tx_ids": [2, 3]})
    whole = await api.get_questions()
    assert [item["text"] for item in whole["items"]] == [long] * 3 and not whole["has_more"]
    monkeypatch.setattr(open_questions, "LIMIT", 2)
    cut = await api.get_questions()
    assert len(cut["items"]) == 2 and cut["has_more"]
    first = cut["items"][0]
    assert await api.reject_suggestion(api.Refusal(seen=first["seen"]), first["id"]) == {"ok": True}


async def test_raw_list_keeps_hidden_content_out(ledger):
    await create_tables()
    await suggestions.suggest("question", "a", {"question": "SENTINEL", "tx_ids": [2, 5]})
    await suggestions.suggest("question", "b", {"question": "своё", "tx_ids": [2, 3]})
    own, mixed = (await api.get_suggestions())["items"]
    assert own["payload"]["question"] == "своё"
    assert mixed["payload"]["hidden"] == 1 and "SENTINEL" not in str(mixed)
    assert not {"tx_id", "target_id", "key"} & mixed.keys()


async def _refused(item):
    with pytest.raises(HTTPException) as refused:
        await api.reject_suggestion(api.Refusal(seen=item["seen"]), item["id"])
    assert refused.value.status_code == 409 and await suggestions.count() == 1
    return refused.value.detail


async def test_refusal_of_a_question_that_changed_after_it_was_shown_keeps_it_open(ledger):
    await create_tables()
    await suggestions.ask_owner(2, {"question": "Что это?"})
    (shown,) = (await api.get_questions())["items"]
    await suggestions.ask_owner(2, {"question": "Что это?", "similar": {"tx_ids": [2, 3]}})
    assert "изменился" in await _refused(shown)
    (fresh,) = (await api.get_questions())["items"]
    assert await api.reject_suggestion(api.Refusal(seen=fresh["seen"]), fresh["id"]) == {"ok": True}


async def test_account_that_left_the_contour_after_the_question_was_shown_keeps_it_open(ledger, monkeypatch):
    await create_tables()
    await suggestions.suggest("question", "a", {"question": "Что?", "tx_ids": [2, 7]})
    (shown,) = (await api.get_questions())["items"]

    async def fewer():
        return {"mono:k1"}

    monkeypatch.setattr(scope, "confirmed_refs", fewer)
    assert "вне личных счетов" in await _refused(shown)


async def test_operation_without_an_automatic_pass_is_still_a_question(ledger):
    await create_tables()
    await suggestions.suggest("question", "text:a", {"question": "Что?", "tx_ids": [7]})
    (item,) = (await api.get_questions())["items"]
    assert [(tx["id"], tx["open"]) for tx in item["operations"]] == [(7, True)]
