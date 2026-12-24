"""Переключатель FINANCE_READ: kv / shadow / pg_fallback."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import pytest
from dashboard.console.studio_team import finance_read as fr
from dashboard.console.studio_team import finance_read_stats as stats

KV = [{"id": "a", "amount": "1"}, {"id": "b", "amount": "2"}]


@pytest.fixture(autouse=True)
def own_totals(monkeypatch):
    for name, empty in (("_totals", {}), ("_unsaved", set()), ("_writers", set())):
        monkeypatch.setattr(stats, name, empty)


@pytest.fixture
def stores(monkeypatch):
    monkeypatch.setattr(fr.stats, "record", lambda *args, **kwargs: None)
    calls = {"kv": 0, "pg": 0}

    async def kv_rows(kind):
        calls["kv"] += 1
        return KV

    async def kv_find(kind, key):
        calls["kv"] += 1
        return KV[0]

    async def pg_rows():
        calls["pg"] += 1
        return pg["rows"]

    async def pg_fresh():
        calls["pg"] += 1
        return None if pg.get("stale") else pg["rows"]

    async def pg_find(key):
        calls["pg"] += 1
        return pg["rows"][0]

    async def pg_find_fresh(key):
        calls["pg"] += 1
        return (not pg.get("stale")), pg["rows"][0] if pg["rows"] else None

    pg = {"rows": [dict(r) for r in KV]}
    monkeypatch.setattr(fr.st, "rows", kv_rows)
    monkeypatch.setattr(fr.st, "find", kv_find)
    monkeypatch.setattr(fr.repo, "records_all", pg_rows)
    monkeypatch.setattr(fr.repo, "record_all", pg_find)
    monkeypatch.setattr(fr.repo, "records_if_fresh", pg_fresh)
    monkeypatch.setattr(fr.repo, "record_if_fresh", pg_find_fresh)
    return calls, pg


def test_mode_defaults_to_kv(monkeypatch):
    monkeypatch.delenv("FINANCE_READ", raising=False)
    assert fr.mode() == "kv"
    monkeypatch.setenv("FINANCE_READ", "nonsense")
    assert fr.mode() == "kv"
    monkeypatch.setenv("FINANCE_READ", " Shadow ")
    assert fr.mode() == "shadow"


@pytest.mark.asyncio
async def test_kv_mode_never_touches_pg(monkeypatch, stores):
    calls, _ = stores
    monkeypatch.setenv("FINANCE_READ", "kv")
    assert await fr.rows("finance") == KV
    assert await fr.find("finance", "a") == KV[0]
    assert calls["pg"] == 0


@pytest.mark.asyncio
async def test_other_stores_stay_on_kv(monkeypatch, stores):
    calls, _ = stores
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    assert await fr.rows("finance_balances") == KV
    assert calls["pg"] == 0


@pytest.mark.asyncio
async def test_shadow_returns_kv_and_logs_count_without_amounts(monkeypatch, stores, caplog):
    _, pg = stores
    pg["rows"] = [{"id": "a", "amount": "999"}]
    monkeypatch.setenv("FINANCE_READ", "shadow")
    with caplog.at_level(logging.INFO, logger="dashboard.finance_read"):
        assert await fr.rows("finance") == KV
    text = caplog.text
    assert "kv=2 pg=1 differ=2" in text
    assert "999" not in text


@pytest.mark.asyncio
async def test_shadow_survives_pg_error(monkeypatch, stores):
    async def boom():
        raise RuntimeError("secret detail")

    monkeypatch.setattr(fr.repo, "records_all", boom)
    monkeypatch.setenv("FINANCE_READ", "shadow")
    assert await fr.rows("finance") == KV


@pytest.mark.asyncio
async def test_pg_fallback_reads_pg_then_falls_back(monkeypatch, stores, caplog):
    calls, pg = stores
    pg["rows"] = [{"id": "p"}]
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    assert await fr.rows("finance") == [{"id": "p"}]
    assert await fr.find("finance", "p") == {"id": "p"}
    assert calls["kv"] == 0

    async def boom(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(fr.repo, "records_if_fresh", boom)
    monkeypatch.setattr(fr.repo, "record_if_fresh", boom)
    with caplog.at_level(logging.WARNING, logger="dashboard.finance_read"):
        assert await fr.rows("finance") == KV
        assert await fr.find("finance", "a") == KV[0]
    assert "secret detail" not in caplog.text


@pytest.mark.asyncio
async def test_pg_fallback_stale_mirror_reads_kv(monkeypatch, stores):
    _, pg = stores
    pg["rows"] = [{"id": "lagging"}]
    pg["stale"] = True
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    assert await fr.rows("finance") == KV
    assert await fr.find("finance", "a") == KV[0]


@pytest.mark.asyncio
async def test_route_with_pg_fallback_reads_pg_and_survives_failure(sqlite_db, monkeypatch):
    from console_kit import client, console_app
    from dashboard.console.studio_team import state as state_

    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    url = "/console/api/finance?month=2026-01"

    async def failing():
        raise RuntimeError("no fin_records")

    async with client(console_app()) as c:
        body = {"kind": "expense", "amount": "1.00", "title": "KV", "day": "2026-01-03", "account": "Банк",
                "currency": "USD", "rev": 0, "payer": "self", "account_owner": "self"}
        assert (await c.post("/console/api/finance/6f1c2b1e-0000-4000-8000-000000000001", json=body)).status_code == 200
        before = await c.get(url)  # таблиц в SQLite нет: настоящий сбой, ответ из KV
        assert before.status_code == 200 and "KV" in before.text
        doc = {**await state_.find("finance", "6f1c2b1e-0000-4000-8000-000000000001"), "title": "PG"}

        async def pg_records():
            return [doc]

        monkeypatch.setattr(fr.repo, "records_if_fresh", pg_records)
        assert "PG" in (await c.get(url)).text
        monkeypatch.setattr(fr.repo, "records_if_fresh", failing)  # сбой таблиц: тот же ответ из KV
        after = await c.get(url)
        assert after.status_code == 200 and after.json() == before.json()
    await stats.drain()


async def _day(mode: str) -> dict:
    await stats.drain()
    [doc] = [d for d in await fr.st.rows(stats.STORE) if d["mode"] == mode]
    return doc


@pytest.mark.asyncio
async def test_shadow_counts_survive_in_the_database(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_READ", "shadow")
    await fr.st.put("finance", "a", {"amount": "777.77", "title": "Секретная покупка"})
    tables = [dict(d) for d in await fr.st.rows("finance")]

    async def records():
        return tables

    async def record(key):
        return tables[0]

    async def boom():
        raise RuntimeError("777.77")

    monkeypatch.setattr(fr.repo, "records_all", records)
    monkeypatch.setattr(fr.repo, "record_all", record)
    await fr.rows("finance")
    await fr.find("finance", "a")
    doc = await _day("shadow")
    assert (doc["same"], doc["differ"], doc["error"], doc["documents_differ"]) == (2, 0, 0, 0)
    assert "last_problem" not in doc
    tables = [{**tables[0], "amount": "1"}, {"id": "extra"}]
    await fr.rows("finance")
    assert (await _day("shadow"))["last_problem"]["outcome"] == "differ"
    monkeypatch.setattr(fr.repo, "records_all", boom)
    assert [d["id"] for d in await fr.rows("finance")] == ["a"]
    doc = await _day("shadow")
    assert (doc["same"], doc["differ"], doc["error"], doc["documents_differ"]) == (2, 1, 1, 2)
    assert doc["last_problem"]["error"] == "RuntimeError"
    assert "777" not in str(doc) and "Секретная" not in str(doc)


@pytest.mark.asyncio
async def test_pg_fallback_counts_table_reads_and_fallbacks(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    answers = [[{"id": "p"}], None]

    async def fresh():
        if not answers:
            raise RuntimeError
        return answers.pop(0)

    monkeypatch.setattr(fr.repo, "records_if_fresh", fresh)
    assert await fr.rows("finance") == [{"id": "p"}]
    assert await fr.rows("finance") == [] and await fr.rows("finance") == []
    doc = await _day("pg_fallback")
    assert (doc["table"], doc["stale"], doc["error"]) == (1, 1, 1)


@pytest.mark.asyncio
async def test_kv_mode_writes_no_counts(sqlite_db, monkeypatch):
    monkeypatch.delenv("FINANCE_READ", raising=False)
    await fr.rows("finance")
    await stats.drain()
    assert await fr.st.rows(stats.STORE) == []


@pytest.mark.asyncio
async def test_failed_counter_does_not_break_the_page(sqlite_db, monkeypatch, caplog):
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")

    async def records():
        return [{"id": "p"}]

    def broken():
        raise RuntimeError("secret detail")

    monkeypatch.setattr(fr.repo, "records_if_fresh", records)
    monkeypatch.setattr(stats, "get_session", broken)
    with caplog.at_level(logging.WARNING, logger="dashboard.finance_read"):
        assert await fr.rows("finance") == [{"id": "p"}]
        await stats.drain()
    assert "stats not saved: RuntimeError" in caplog.text and "secret detail" not in caplog.text


@pytest.mark.asyncio
async def test_slow_counter_never_delays_the_page_and_does_not_pile_up(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    release, started, session = asyncio.Event(), [], stats.get_session

    async def records():
        return [{"id": "p"}]

    @asynccontextmanager
    async def slow():
        started.append(1)
        await release.wait()
        async with session() as s:
            yield s

    monkeypatch.setattr(fr.repo, "records_if_fresh", records)
    monkeypatch.setattr(stats, "get_session", slow)
    for _ in range(4):
        assert await asyncio.wait_for(fr.rows("finance"), 1) == [{"id": "p"}]
    await asyncio.sleep(0.05)
    assert len(started) == 1  # пишет одна задача, очереди нет
    release.set()
    await stats.drain()
    assert stats._unsaved == set()


@pytest.mark.asyncio
async def test_failed_counter_leaves_the_transaction_of_the_caller_alone(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")

    async def records():
        return [{"id": "p"}]

    def broken():
        raise RuntimeError

    monkeypatch.setattr(fr.repo, "records_if_fresh", records)
    monkeypatch.setattr(stats, "get_session", broken)
    async with fr.st.atomic():
        await fr.st.put("note", "n1", {"text": "x"})
        assert await fr.rows("finance") == [{"id": "p"}]
        await stats.drain()
        await fr.st.put("note", "n2", {"text": "y"})
    assert {d["id"] for d in await fr.st.rows("note")} == {"n1", "n2"}


@pytest.mark.asyncio
async def test_reads_during_a_database_failure_are_saved_later_and_the_failure_is_visible(sqlite_db, monkeypatch):
    session, down = stats.get_session, [True]

    def connect():
        if down:
            raise ConnectionError("secret detail")
        return session()

    monkeypatch.setattr(stats, "get_session", connect)
    monkeypatch.setattr(stats, "RETRY_S", 0.01)
    for _ in range(30):
        stats.record("shadow", "same")
    stats.record("shadow", "differ", differ=2)
    await asyncio.sleep(0.05)
    assert await fr.st.rows(stats.STORE) == []
    down.clear()
    async with asyncio.timeout(2):
        while stats._unsaved:  # без новых чтений: задача повторяет сама
            await asyncio.sleep(0.01)
    [doc] = await fr.st.rows(stats.STORE)
    assert (doc["reads"], doc["same"], doc["differ"], doc["documents_differ"]) == (31, 30, 1, 2)
    assert doc["failed_writes"] >= 1 and doc["last_failed_write"]["error"] == "ConnectionError"
    assert "stopped_at" not in doc and "secret" not in str(doc)


@pytest.mark.asyncio
async def test_restart_opens_new_documents_and_a_clean_stop_is_marked(sqlite_db, monkeypatch):
    stats.record("shadow", "differ", differ=1)
    await stats.stop()
    monkeypatch.setattr(stats, "PROCESS", "next")
    stats._totals.clear()
    stats.record("shadow", "same")
    await stats.drain()
    docs = {d["process"]: d for d in await fr.st.rows(stats.STORE)}
    first = next(d for name, d in docs.items() if name != "next")
    assert len(docs) == 2 and first["differ"] == 1 and first["stopped_at"]
    assert docs["next"]["differ"] == 0 and "stopped_at" not in docs["next"]


@pytest.mark.asyncio
async def test_repeated_write_does_not_double_the_count(sqlite_db):
    stats.record("shadow", "same")
    await stats.drain()
    stats._unsaved.update(stats._totals)
    await stats.drain()
    assert (await _day("shadow"))["reads"] == 1
