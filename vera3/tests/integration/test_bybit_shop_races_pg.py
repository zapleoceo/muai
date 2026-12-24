"""PostgreSQL, две сессии: магазин Bybit и закрытие отдельного вопроса рядом с ответом владельца. Данные выдуманы."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, datetime

import pytest
import pytest_asyncio
from dashboard.console.finance import bybit, bybit_sync, ledger
from dashboard.console.financier import deps, pair_questions, suggestions
from dashboard.console.studio_team import state as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_finance_explanations_pg import _close_test_connections
from test_finance_tables_pg import SCOPE, _migrated, _sql
from test_financier_backlog_pg import TABLES
from test_financier_runs_migration_pg import (  # noqa: F401 — фикстура схемы
    _apply,
    _url,
    db,
)
from vera_shared.finance import explain_repo, feed, repo

pytestmark = pytest.mark.asyncio
MONTH, PROOF, REF = "2026-01", "c" * 64, "bybit:" + SCOPE
NOW = datetime(2026, 12, 22, 12, 0)
ANSWERS = {"feed": (feed, lambda tx: feed.classify({REF}, tx, "Еда")),
           "edit": (explain_repo, lambda tx: explain_repo.owner_edit(tx, "Еда"))}


@pytest_asyncio.fixture
async def shop(pg_schema_reset, monkeypatch):
    """Покупка сохранена без магазина, у неё есть объяснение кода; следующее чтение магазин называет."""
    conn = await _migrated(pg_schema_reset)
    try:
        await conn.execute(_sql("106_fin_explanations.sql"))
        at = int(datetime(2026, 1, 2, 12, tzinfo=st.TZ).timestamp() * 1000)
        card = {"id": PROOF, "kind": "expense", "amount": "5", "currency": "USD", "at": at}
        result = {"configured": True, "scope": "all", "transactions": [card], "errors": []}

        async def snapshot(left, right):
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
        words = explain_repo.Explained("x", "rule", 0.9, "r")
        assert await asyncio.wait_for(explain_repo._save(tx, words, {REF}, "run"), 5)
        return found

    monkeypatch.setattr(repo, "owner_answered", then_explain)
    await asyncio.wait_for(bybit_sync.sync(MONTH), 10)
    assert await _copies(conn, tx) == NAMED


@pytest_asyncio.fixture
async def asked(db, monkeypatch):  # noqa: F811
    """Общий вопрос 1 об операциях 3 и 4 и прежний отдельный вопрос 2 об операции 4."""
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    await conn.execute("ALTER TABLE fin_explanations ADD COLUMN edited_by_owner boolean NOT NULL DEFAULT false")
    for key, payload in ((3, {"question": "?", "similar": {"tx_ids": [3, 4]}}), (4, {"question": "?"})):
        await conn.execute("INSERT INTO financier_suggestions (kind, key, tx_id, payload, created_at)"
                           " VALUES ('question', $1, $2, $3::jsonb, now())", str(key), key, json.dumps(payload))
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (deps, st, suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)
    try:
        yield conn
    finally:
        await engine.dispose()


async def _states(conn):
    rows = await conn.fetch("SELECT status, decided_by FROM financier_suggestions ORDER BY id")
    return [tuple(row) for row in rows]


OPEN, BY_CODE, BY_OWNER = ("open", None), ("rejected", "financier:revision"), ("rejected", "owner")


@pytest.mark.parametrize("change, left", [
    ("UPDATE financier_suggestions SET status = 'rejected', decided_by = 'owner' WHERE id = 1", [BY_OWNER, OPEN]),
    ("UPDATE financier_suggestions SET payload = '{\"similar\": {\"tx_ids\": [3]}}' WHERE id = 1", [OPEN, OPEN]),
    ("DELETE FROM financier_suggestions WHERE id = 1", [OPEN]),
    ("UPDATE fin_transactions SET status = 'explained', explained_by = 'owner' WHERE id = 4", [OPEN, OPEN]),
    ("UPDATE financier_suggestions SET status = 'rejected', decided_by = 'owner' WHERE id = 2", [OPEN, BY_OWNER]),
], ids=["group closed", "group narrowed", "group withdrawn", "operation answered", "single refused"])
async def test_single_question_stays_when_the_group_changed_meanwhile(asked, change, left):
    async with asked.transaction():
        await asked.execute(change)
        closing = asyncio.create_task(pair_questions.close_covered(4, NOW))
        await asyncio.sleep(1)
        assert not closing.done()  # прочитал прежнее состояние и ждёт блокировку
    await asyncio.wait_for(closing, 10)
    assert await _states(asked) == left


async def test_refusal_after_the_check_waits_and_is_kept(asked, monkeypatch):
    real, refusals = repo.owner_answered, []

    async def then_refuse(*args):
        found = await real(*args)
        refusals.extend(asyncio.create_task(suggestions.reject(ident)) for ident in (1, 2))
        await asyncio.sleep(1)
        assert not any(task.done() for task in refusals)
        return found

    monkeypatch.setattr(repo, "owner_answered", then_refuse)
    await asyncio.wait_for(pair_questions.close_covered(4, NOW), 10)
    assert await asyncio.wait_for(asyncio.gather(*refusals), 10) == [True, False]
    assert await _states(asked) == [BY_OWNER, BY_CODE]


async def test_closing_and_widening_together_do_not_deadlock(asked):
    await asked.execute("INSERT INTO financier_suggestions (kind, key, tx_id, payload, created_at) VALUES ('explanation', '3', 3,"
                        " '{\"similar\": {\"tx_ids\": [3, 4]}}', now())")
    similar = {"tx_ids": [3, 4], "count": 2}
    for _ in range(10):
        await asyncio.wait_for(asyncio.gather(*(suggestions.widen_group(similar) for _ in range(3)),
                                              pair_questions.close_covered(4, NOW)), 20)
    assert await _states(asked) == [OPEN, BY_CODE, OPEN]
