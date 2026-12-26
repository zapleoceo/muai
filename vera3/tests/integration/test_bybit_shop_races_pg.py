"""PostgreSQL, две сессии: магазин Bybit и закрытие отдельного вопроса рядом с ответом владельца. Данные выдуманы."""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import date, datetime

import pytest
import pytest_asyncio
from dashboard.console.finance import bybit, bybit_sync, ledger
from dashboard.console.financier import (
    backlog,
    deps,
    deps_ledger,
    deps_plan,
    journal,
    open_questions,
    pair_questions,
    review_memory,
    suggestion_groups,
    suggestions,
)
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
from vera_shared.db import engine as engine_module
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
    for module in (deps, st, review_memory, suggestion_groups, suggestions):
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
        await asyncio.wait_for(asyncio.gather(*(suggestion_groups.widen_group(similar) for _ in range(3)),
                                              pair_questions.close_covered(4, NOW)), 20)
    assert await _states(asked) == [OPEN, BY_CODE, OPEN]


FINANCIER = "DROP TABLE IF EXISTS financier_runs, financier_suggestions, financier_seen"
REFS = {"mono:k1"}


@pytest_asyncio.fixture
async def group(pg_schema_reset, monkeypatch):
    """Настоящие таблицы. Операции a, b, c одного магазина: общий вопрос на a и прежний отдельный вопрос о b."""
    conn = await _migrated(pg_schema_reset)
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"lock_timeout": "8s"}})
    try:
        await conn.execute(FINANCIER)
        for name in ("106_fin_explanations", "108_financier_runs", "128_fin_explain_rule_source", "133_fin_explain_rule_kind"):
            await conn.execute(_sql(f"{name}.sql"))
        engine_module.AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)  # сбросит close_engine
        monkeypatch.setenv("FINANCE_EXPLAIN", "off")
        # Пульт читает TOKEN_SECRET при импорте, в интеграционном прогоне его задаём сами.
        monkeypatch.setenv("TOKEN_SECRET", os.environ.get("TOKEN_SECRET") or "x" * 64)
        from dashboard.console.finance import feed_api

        async def confirmed():
            return REFS

        monkeypatch.setattr(feed_api.scope, "confirmed_refs", confirmed)
        ids = [await conn.fetchval(
            "INSERT INTO fin_transactions (account_id, external_hash, op_type, at, day, amount, currency, counterparty_raw)"
            " SELECT id, $1, 'card', '2026-01-05 09:00+00', '2026-01-05', -5, 'UAH', 'Shop One' FROM fin_accounts"
            " WHERE provider_ref = 'mono:k1' RETURNING id", f"race:{n}") for n in "abc"]
        similar = {"tx_ids": ids, "count": 3}
        await suggestions.ask_owner(ids[0], {"question": "?", "similar": similar})
        await suggestions.ask_owner(ids[1], {"question": "?"})
        yield conn, ids, similar
    finally:
        await engine.dispose()
        await conn.execute(FINANCIER)
        await _close_test_connections(conn)


async def _classify(tx_id, *, future=False):
    """Обработчик HTTP; импорт после фикстуры `group`, она задаёт TOKEN_SECRET."""
    from dashboard.console.finance import feed_api

    return (await feed_api.classify(tx_id, feed_api.Classify(explanation="Еда", future=future)))["rule"]


async def _answer_route(answered, ids):
    """Весь путь ответа: обработчик HTTP с правилом, затем шаги прохода: общее предложение, предложения по правилу."""
    assert await _classify(answered, future=True)
    await backlog._share_answers(REFS)
    for tx in await deps_ledger.transactions(REFS, ids=[ident for ident in ids if ident != answered]):
        assert await suggestions.rule_offer(tx["id"], await deps_plan.rule_explanation(tx))


async def _refusal_route(ident):
    row = next(row for row in await suggestions.open_list() if row["id"] == ident)
    return await open_questions.refuse(ident, suggestions.content_mark(row))


async def _overlap(conn, first, second):
    """Оба маршрута стоят на занятых строках в заданном порядке, затем идут одновременно."""
    async with conn.transaction():
        await conn.execute("SELECT id FROM financier_suggestions WHERE status = 'open' ORDER BY id FOR UPDATE")
        await conn.execute("SELECT id FROM fin_transactions WHERE external_hash LIKE 'race:%' ORDER BY id FOR UPDATE")
        started = [asyncio.create_task(first())]
        await asyncio.sleep(0.7)
        started.append(asyncio.create_task(second()))
        await asyncio.sleep(0.7)
        assert not any(task.done() for task in started)
    return await asyncio.wait_for(asyncio.gather(*started), 20)


async def _nothing_lost(conn, ids, answered):
    said = await conn.fetch("SELECT id FROM fin_transactions WHERE explained_by = 'owner' AND explanation = 'Еда'")
    assert [row["id"] for row in said] == [answered]
    named = {ident for row in await journal.naming(ids) if row["status"] == "open" for ident in journal.named_in(row)}
    assert named >= set(ids) - {answered}  # о каждой операции без ответа владельца по-прежнему спрашивают
    assert await conn.fetchval("SELECT count(*) FROM financier_suggestions WHERE decided_by = 'owner'") == 0


@pytest.mark.parametrize("answer_first", [True, False])
@pytest.mark.parametrize("other", ["close_covered", "widen_group"])
@pytest.mark.parametrize("answered", [0, 1], ids=["group operation", "single operation"])
async def test_whole_answer_route_beside_the_pass(group, answer_first, other, answered):
    conn, ids, similar = group
    routes = [lambda: _answer_route(ids[answered], ids),
              (lambda: pair_questions.close_covered(ids[1], NOW)) if other == "close_covered"
              else (lambda: suggestion_groups.widen_group(similar))]
    await _overlap(conn, *(routes if answer_first else reversed(routes)))
    await _nothing_lost(conn, ids, ids[answered])


@pytest.mark.parametrize("refusal_first", [True, False])
@pytest.mark.parametrize("other", ["close_covered", "widen_group"])
async def test_whole_refusal_route_beside_the_pass(group, refusal_first, other):
    """Отказ от общего вопроса сохраняется в любом порядке, отдельный вопрос закрыт, только если общий ещё был открыт."""
    conn, ids, similar = group
    asked = next(row["id"] for row in await suggestions.open_list() if row["tx_id"] == ids[0])
    routes = [lambda: _refusal_route(asked),
              (lambda: pair_questions.close_covered(ids[1], NOW)) if other == "close_covered"
              else (lambda: suggestion_groups.widen_group(similar))]
    await _overlap(conn, *(routes if refusal_first else reversed(routes)))
    states = await _states(conn)
    assert states[0] == BY_OWNER
    assert states[1] == (BY_CODE if other == "close_covered" and not refusal_first else OPEN)


@pytest.mark.parametrize("share_first", [True, False])
async def test_sharing_a_repeated_answer_beside_close_covered(group, share_first):
    """Общее предложение старше нового вопроса о группе: без общего замка строки занимались в разном порядке."""
    conn, (a, b, c), _ = group
    await _classify(a)
    await backlog._share_answers(REFS)  # без правила: общее предложение остаётся за b и c
    await suggestions.ask_owner(c, {"question": "?", "similar": {"tx_ids": [b, c]}})
    routes = [lambda: backlog._share_answers(REFS), lambda: pair_questions.close_covered(b, NOW)]
    await _overlap(conn, *(routes if share_first else reversed(routes)))
    await _nothing_lost(conn, [a, b, c], a)
