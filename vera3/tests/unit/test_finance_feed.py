"""F6: лента транзакций и разбор неизвестных — фильтры, личный контур, разбор в одно действие, флаг."""
from datetime import timedelta

import pytest
from dashboard.console.finance import feed_api, scope
from fastapi import HTTPException
from sqlalchemy import text
from vera_shared.finance import feed
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

DDL = (
    "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, source TEXT, name TEXT, currency TEXT, provider_ref TEXT)",
    "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, op_type TEXT, at TIMESTAMP,"
    " amount NUMERIC, currency TEXT, counterparty_raw TEXT, category TEXT, description TEXT, status TEXT,"
    " explanation TEXT, explained_by TEXT, confidence REAL, explained_at TIMESTAMP, updated_at TIMESTAMP)",
    "CREATE TABLE fin_tx_links (tx_id INTEGER, event_id INTEGER, kind TEXT)",
)
REFS = {"mono:k1", "bybit:S"}
H = timedelta(hours=1)


async def seed(db, rows):
    async with db() as s:
        for ddl in DDL:
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Моя карта','UAH','mono:k1'),"
                             "(2,'mono','Карта мамы','UAH','mono:k2'),(3,'bybit','Bybit','USD','bybit:S')"))
        for n, account, op, age, amount, who, status in rows:
            await s.execute(text(
                "INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, counterparty_raw, status)"
                " VALUES (:n,:a,:op,:at,:amount,'UAH',:who,:status)"),
                {"n": n, "a": account, "op": op, "at": utc_naive_now() - age * H, "amount": amount, "who": who,
                 "status": status})
        await s.execute(text("INSERT INTO fin_tx_links VALUES (1, 77, 'receipt')"))


ROWS = [(1, 1, "statement", 1, "-100", "Кафе Луна", "explained"), (2, 1, "statement", 2, "-50", "Neko", "unknown"),
        (3, 1, "statement", 3, "-70", "neko ", "needs_owner"), (4, 1, "statement", 4, "300", "Neko", "unknown"),
        (5, 2, "statement", 5, "-9", "Чужое", "unknown"), (6, 3, "execution", 6, "-1", "биржа", "unknown"),
        (7, 3, "card", 7, "-5", "Shop", None), (8, 1, "statement", 8, "-20", "Neko", "unknown")]


async def ids(**kw):
    return [i["id"] for i in (await feed.page(REFS, **kw))["items"]]


async def test_personal_postings_newest_first(sqlite_db):
    await seed(sqlite_db, ROWS)
    assert await ids() == [1, 2, 3, 4, 7, 8]  # без чужого счёта и журнала биржи


async def test_filters(sqlite_db):
    await seed(sqlite_db, ROWS)
    assert await ids(account_id=3) == [7]
    assert await ids(sign="in") == [4]
    assert await ids(sign="out", status="unknown") == [2, 3, 8]
    assert await ids(status="explained") == [1]
    assert await ids(status="pending") == [7]
    assert await feed.review_count(REFS) == 4
    assert await feed.page(set()) == {"items": [], "next": None}


async def test_pagination_has_no_gaps_or_repeats(sqlite_db):
    await seed(sqlite_db, ROWS)
    seen, before = [], ""
    while True:
        got = await feed.page(REFS, limit=2, before=before)
        seen += [i["id"] for i in got["items"]]
        if not got["next"]:
            break
        before = got["next"]
    assert seen == [1, 2, 3, 4, 7, 8]


async def test_row_shape_and_links(sqlite_db):
    await seed(sqlite_db, ROWS)
    first = (await feed.page(REFS))["items"][0]
    assert first["links"] == [{"event_id": 77, "kind": "receipt"}]
    assert (first["sign"], first["status"], first["account"]["label"]) == ("out", "explained", "Mono")
    assert (await feed.page(REFS, status="pending"))["items"][0]["status"] == "pending"


async def test_classify_default_is_only_this_record(sqlite_db):
    await seed(sqlite_db, ROWS)
    assert await feed.classify(REFS, 2, "  Кофе   в Neko ") == [2]
    async with sqlite_db() as s:
        row = (await s.execute(text("SELECT status, explanation, explained_by, confidence FROM fin_transactions WHERE id=2"))).one()
        others = (await s.execute(text("SELECT status FROM fin_transactions WHERE id IN (3,4,8) ORDER BY id"))).scalars().all()
    assert tuple(row) == ("explained", "Кофе в Neko", "owner", 1.0)
    assert list(others) == ["needs_owner", "unknown", "unknown"]  # похожие не тронуты


async def test_classify_batch_is_explicit_and_counted(sqlite_db):
    await seed(sqlite_db, ROWS)
    assert await feed.similar_count(REFS, 2) == 2  # 3 и 8: тот же контрагент без учёта регистра, тот же знак; доход (4) нет
    assert await feed.classify(REFS, 2, "Кофе", similar=True) == [2, 3, 8]
    assert await feed.review_count(REFS) == 1  # остался только доход (4)
    async with sqlite_db() as s:
        assert await s.scalar(text("SELECT status FROM fin_transactions WHERE id=4")) == "unknown"


async def test_stale_tab_cannot_overwrite_confirmed_record(sqlite_db):
    await seed(sqlite_db, ROWS)
    await feed.classify(REFS, 3, "Подтверждено владельцем", similar=False)
    with pytest.raises(feed.AlreadyDecided):  # устаревшая вкладка отвечает на уже разобранную
        await feed.classify(REFS, 3, "Другой ответ")
    # пакет из устаревшей вкладки не трогает подтверждённые и не возвращает их id
    assert await feed.classify(REFS, 2, "Кофе", similar=True) == [2, 8]
    async with sqlite_db() as s:
        row = (await s.execute(text("SELECT explanation FROM fin_transactions WHERE id=3"))).scalar()
    assert row == "Подтверждено владельцем"


async def test_classify_refuses_outside_contour_and_empty(sqlite_db):
    await seed(sqlite_db, ROWS)
    for bad in (5, 6, 999):  # чужой счёт, журнал биржи, нет такой
        with pytest.raises(feed.NotFound):
            await feed.classify(REFS, bad, "x")
    with pytest.raises(ValueError):
        await feed.classify(REFS, 2, "   ")
    assert await feed.review_count(REFS) == 4


async def test_flag_off_by_default(monkeypatch, sqlite_db):
    monkeypatch.delenv("FINANCE_FEED", raising=False)
    assert feed.enabled() is False
    assert await feed_api.state() == {"enabled": False}
    with pytest.raises(HTTPException) as err:
        feed_api._on()
    assert err.value.status_code == 404
    monkeypatch.setenv("FINANCE_FEED", "bogus")
    assert feed.shown() is False
    with pytest.raises(ValueError):
        feed.enabled()


async def test_api_on(monkeypatch, sqlite_db):
    await seed(sqlite_db, ROWS)
    monkeypatch.setenv("FINANCE_FEED", "on")

    async def refs():
        return REFS
    monkeypatch.setattr(scope, "confirmed_refs", refs)
    state = await feed_api.state()
    assert state["enabled"] and state["review"] == 4 and "Доход" in state["presets"]
    got = await feed_api.get_feed(account=0, sign="", status="unknown", before="", limit=50)
    assert [i["id"] for i in got["items"]] == [2, 3, 4, 8] and got["review"] == 4 and len(got["accounts"]) == 2
    assert await feed_api.classify(2, feed_api.Classify(explanation="Кофе")) == {"updated": [2]}
    assert (await feed_api.similar(3)) == {"count": 1}
    with pytest.raises(HTTPException) as err:
        await feed_api.classify(5, feed_api.Classify(explanation="x"))
    assert err.value.status_code == 404
    with pytest.raises(HTTPException) as err:
        await feed_api.classify(2, feed_api.Classify(explanation="снова"))
    assert err.value.status_code == 409
