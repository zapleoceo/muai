"""F6: лента транзакций и разбор неизвестных — фильтры, личный контур, разбор в одно действие, флаг."""
from datetime import timedelta
from hashlib import sha256

import pytest
from dashboard.console.finance import bybit, bybit_setup, feed_api, scope
from fastapi import HTTPException
from sqlalchemy import text
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.finance import feed
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

DDL = (
    "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, source TEXT, name TEXT, currency TEXT, provider_ref TEXT)",
    "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, op_type TEXT, at TIMESTAMP,"
    " day DATE, external_hash TEXT,"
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
                "INSERT INTO fin_transactions (id, account_id, op_type, at, day, external_hash, amount, currency, counterparty_raw, status)"
                " VALUES (:n,:a,:op,:at,date(:at),'op:' || :n,:amount,'UAH',:who,:status)"),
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


async def test_classify_changes_only_this_record(sqlite_db):
    await seed(sqlite_db, ROWS)
    await feed.classify(REFS, 2, "  Кофе   в Neko ")
    async with sqlite_db() as s:
        row = (await s.execute(text("SELECT status, explanation, explained_by, confidence FROM fin_transactions WHERE id=2"))).one()
        others = (await s.execute(text("SELECT status FROM fin_transactions WHERE id IN (3,4,8) ORDER BY id"))).scalars().all()
    assert tuple(row) == ("explained", "Кофе в Neko", "owner", 1.0)
    assert list(others) == ["needs_owner", "unknown", "unknown"]  # похожих по имени не трогаем


async def test_already_closed_gives_conflict_and_changes_nothing(sqlite_db):
    await seed(sqlite_db, ROWS)
    await feed.classify(REFS, 3, "Подтверждено владельцем")  # 3 закрыта; 2 и 8 того же контрагента ещё открыты
    with pytest.raises(feed.AlreadyDecided):  # устаревшая вкладка отвечает на уже разобранную
        await feed.classify(REFS, 3, "Другой ответ")
    async with sqlite_db() as s:
        rows = {r.id: (r.status, r.explanation) for r in (await s.execute(text(
            "SELECT id, status, explanation FROM fin_transactions WHERE id IN (2,3,8)"))).all()}
    assert rows == {2: ("unknown", None), 3: ("explained", "Подтверждено владельцем"), 8: ("unknown", None)}


async def test_owner_may_answer_before_any_automatic_pass(sqlite_db):
    await seed(sqlite_db, ROWS)
    await feed.classify(REFS, 7, "Продукты")
    assert (await feed.named(REFS, {7}))[7]["explained_by"] == "owner"
    with pytest.raises(feed.AlreadyDecided):
        await feed.classify(REFS, 7, "Другой ответ")


async def test_classify_refuses_outside_contour_and_empty(sqlite_db):
    await seed(sqlite_db, ROWS)
    for bad in (5, 6, 999):  # чужой счёт, журнал биржи, нет такой
        with pytest.raises(feed.NotFound):
            await feed.classify(REFS, bad, "x")
    with pytest.raises(ValueError):
        await feed.classify(REFS, 2, "   ")
    assert await feed.review_count(REFS) == 4


async def test_flag_on_by_default_and_off_by_the_switch(monkeypatch, sqlite_db):
    monkeypatch.delenv("FINANCE_FEED", raising=False)
    assert feed.enabled() is True
    monkeypatch.setenv("FINANCE_FEED", "bogus")
    assert feed.enabled() is True  # неверное значение — умолчание
    monkeypatch.setenv("FINANCE_FEED", "off")
    assert feed.enabled() is False
    assert await feed_api.state() == {"enabled": False}
    with pytest.raises(HTTPException) as err:
        feed_api._on()
    assert err.value.status_code == 404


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
    assert await feed_api.classify(2, feed_api.Classify(explanation="Кофе")) == {"updated": [2], "rule": False}
    with pytest.raises(HTTPException) as err:
        await feed_api.classify(5, feed_api.Classify(explanation="x"))
    assert err.value.status_code == 404
    with pytest.raises(HTTPException) as err:
        await feed_api.classify(2, feed_api.Classify(explanation="снова"))
    assert err.value.status_code == 409


async def test_feed_uses_saved_bybit_context_and_drops_the_revoked_account(monkeypatch, sqlite_db):
    for method in ("API_KEY", "API_SECRET", "PRIVATE_KEY_B64", "PRIVATE_KEY_FILE"):
        monkeypatch.delenv(f"VERA_BYBIT_{method}", raising=False)
    monkeypatch.setenv("FINANCE_FEED", "on")
    saved = ("fixture-key", "fixture-pem")

    async def read_saved():
        return saved

    monkeypatch.setattr(bybit_setup, "_read", read_saved)
    await seed(sqlite_db, ROWS)
    key = sha256(saved[0].encode()).hexdigest()
    async with sqlite_db() as s:
        s.add(ConsoleStudioItemRow(kind="finance_mono", id="self", body={"accounts": {"k1": {}}}))
        await s.execute(text("UPDATE fin_accounts SET provider_ref = :ref WHERE id = 3"), {"ref": "bybit:" + key})

    async def read_page():
        return await feed_api.get_feed(account=0, sign="", status="", before="", limit=50)

    first = await read_page()
    assert {i["source"] for i in first["accounts"]} == {"mono", "bybit"}
    assert 7 in {i["id"] for i in first["items"]}
    assert not bybit.configured()  # the saved secret is scoped to the read
    saved = None
    second = await read_page()
    assert {i["source"] for i in second["accounts"]} == {"mono"}
    assert 7 not in {i["id"] for i in second["items"]}
