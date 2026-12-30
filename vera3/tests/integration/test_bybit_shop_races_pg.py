"""PostgreSQL, две сессии: магазин Bybit назван позже, рядом ответ владельца. Данные выдуманы."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime

import pytest
import pytest_asyncio
from dashboard.console.finance import bybit, bybit_sync, ledger
from dashboard.console.studio_team import state as st
from test_finance_explanations_pg import _close_test_connections
from test_finance_tables_pg import SCOPE, _migrated, _sql
from vera_shared.finance import explain_answers, explain_write, feed, repo
from vera_shared.finance.explain_rules import Explained

pytestmark = pytest.mark.asyncio
MONTH, PROOF, REF = "2026-01", "c" * 64, "bybit:" + SCOPE
NOW = datetime(2026, 12, 22, 12, 0)
ANSWERS = {"feed": (feed, lambda tx: feed.classify({REF}, tx, "Еда")),
           "edit": (explain_answers, lambda tx: explain_answers.owner_edit(tx, "Еда"))}


@pytest_asyncio.fixture
async def shop(pg_schema_reset, monkeypatch):
    """Покупка сохранена без магазина, у неё есть объяснение кода; следующее чтение магазин называет."""
    conn = await _migrated(pg_schema_reset)
    try:
        await conn.execute(_sql("106_fin_explanations.sql"))
        at = int(datetime(2026, 1, 2, 12, tzinfo=st.TZ).timestamp() * 1000)
        card = {"id": PROOF, "kind": "expense", "amount": "5", "currency": "USD", "at": at}
        result = {"configured": True, "scope": "all", "transactions": [card], "errors": []}

        async def snapshot(*_):
            return result

        monkeypatch.delenv("FINANCE_EXPLAIN", raising=False)
        monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 7))
        monkeypatch.setattr(bybit, "account_scope", lambda: SCOPE)
        monkeypatch.setattr(bybit, "configured", lambda: True)
        monkeypatch.setattr(bybit, "snapshot", snapshot)
        await bybit_sync.sync(MONTH)
        tx = await conn.fetchval("SELECT id FROM fin_transactions WHERE external_hash = $1", bybit_sync.HASH + PROOF)
        result["transactions"] = [{**card, "merchant": "Shop One"}]
        yield conn, tx
    finally:
        await _close_test_connections(conn)


async def _copies(conn, tx):
    item, = (await st.find(bybit_sync.STORE, f"{SCOPE}/{MONTH}"))["items"].values()
    return item["title"], *await conn.fetchrow("SELECT description, counterparty_raw FROM fin_transactions WHERE id = $1", tx)


BEFORE = ("Покупка по карте · Bybit", "Покупка по карте · Bybit", None)
NAMED = ("Покупка по карте · Shop One", "Покупка по карте · Shop One", "Shop One")


async def _said(conn, tx):
    return await conn.fetchval(
        "SELECT (t.status = 'explained' AND t.explained_by = 'owner') IS TRUE OR EXISTS (SELECT 1 FROM fin_explanations e"
        " WHERE e.tx_id = t.id AND e.edited_by_owner AND e.explanation = 'Еда') FROM fin_transactions t WHERE id = $1", tx)


async def _model_explained(conn, tx):
    await conn.execute("INSERT INTO fin_explanations (tx_id, status, explanation, explained_by)"
                       " VALUES ($1, 'explained', 'x', 'rule')", tx)


@pytest.mark.parametrize("way", ANSWERS)
async def test_answer_started_first_keeps_both_copies(shop, monkeypatch, way):
    """Ответ записан, но ещё не закоммичен: чтение ждёт его и не меняет ни документ, ни строку."""
    conn, tx = shop
    await _model_explained(conn, tx)  # ручная правка идёт по ветке ON CONFLICT DO UPDATE
    module, answer = ANSWERS[way]
    written, go, real = asyncio.Event(), asyncio.Event(), module.get_session

    @asynccontextmanager
    async def held():
        async with real() as s:
            commit = s.commit

            async def later():
                written.set()
                await go.wait()
                await commit()

            s.commit = later
            yield s

    monkeypatch.setattr(module, "get_session", held)
    owner = asyncio.create_task(answer(tx))
    await asyncio.wait_for(written.wait(), 10)
    reading = asyncio.create_task(bybit_sync.sync(MONTH))
    await asyncio.sleep(1)
    assert not reading.done()
    go.set()
    await asyncio.wait_for(asyncio.gather(owner, reading), 10)
    assert await _copies(conn, tx) == BEFORE and await _said(conn, tx)


@pytest.mark.parametrize("way", ANSWERS)
async def test_answer_between_our_read_and_write_waits_for_both_copies(shop, monkeypatch, way):
    """Ответ пришёл между чтением и записью: он ждёт коммита, обе копии меняются вместе, ответ сохраняется."""
    conn, tx = shop
    await _model_explained(conn, tx)
    real, owner = repo.owner_answered, []

    async def then_answer(*args):
        found = await real(*args)
        owner.append(asyncio.create_task(ANSWERS[way][1](tx)))
        await asyncio.sleep(1)
        assert not owner[0].done()
        return found

    monkeypatch.setattr(repo, "owner_answered", then_answer)
    await asyncio.wait_for(bybit_sync.sync(MONTH), 10)
    await asyncio.wait_for(owner[0], 10)
    assert await _copies(conn, tx) == NAMED and await _said(conn, tx)


@pytest.mark.parametrize("way", ANSWERS)
async def test_update_itself_refuses_an_answered_operation(shop, way):
    conn, tx = shop
    await ANSWERS[way][1](tx)
    async with st.atomic(), st._use() as s:  # без предварительного `owner_answered`
        assert await repo.fill_counterparty(s, {bybit_sync.HASH + PROOF: "Shop One"}) == 0
    assert await _copies(conn, tx) == BEFORE


async def test_explanation_by_code_does_not_deadlock_with_the_read(shop, monkeypatch):
    """`_insert` занимает документ контура, затем ссылается на строку; чтение берёт их в обратном порядке."""
    conn, tx = shop
    real = repo.owner_answered

    async def then_explain(*args):
        found = await real(*args)
        words = Explained("x", "rule", 0.9, "r")
        assert await asyncio.wait_for(explain_write._save(tx, words, {REF}, "run"), 5)
        return found

    monkeypatch.setattr(repo, "owner_answered", then_explain)
    await asyncio.wait_for(bybit_sync.sync(MONTH), 10)
    assert await _copies(conn, tx) == NAMED


async def test_late_write_does_not_reopen_a_month_read_to_its_end(shop, monkeypatch):
    """Первая сверка прочитала часть месяца и задержалась перед записью, вторая тем временем его дочитывает."""
    real, seen, both = st.atomic, [], []
    page = {"page": 1, "size": 10, "total": 11, "rows": []}

    async def snapshot(_left, _right, lists, _until):
        seen.append(dict(lists))
        if len(seen) == 1:
            lists["purchases"] = page
            both.append(asyncio.create_task(bybit_sync.sync(MONTH)))
        return {"configured": True, "scope": "all", "transactions": [], "errors": ["partial"] if len(seen) == 1 else []}

    @asynccontextmanager
    async def delayed():
        if asyncio.current_task() is not both[0]:
            await asyncio.wait(both, timeout=2)
        async with real():
            yield

    monkeypatch.setattr(bybit, "snapshot", snapshot)
    monkeypatch.setattr(st, "atomic", delayed)
    first = await asyncio.wait_for(bybit_sync.sync(MONTH), 15)
    second = await asyncio.wait_for(both[0], 15)
    assert (first["errors"], second["errors"]) == (["partial"], [])
    doc = await st.find(bybit_sync.STORE, f"{SCOPE}/{MONTH}")
    assert "progress" not in doc and doc["at"]
    assert seen == [{}, {"purchases": page}]  # вторая продолжила с записанной страницы, а не с того же места
