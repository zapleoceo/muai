"""Переключатель FINANCE_READ: kv / shadow / pg_fallback."""
from __future__ import annotations

import logging
import subprocess
import sys

import pytest
from dashboard.console.studio_team import finance_read as fr

KV = [{"id": "a", "amount": "1"}, {"id": "b", "amount": "2"}]


@pytest.fixture
def stores(monkeypatch):
    monkeypatch.setattr(fr, "_matched", fr.Matched())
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
async def test_shadow_warns_about_differences_without_amounts(monkeypatch, stores, caplog):
    _, pg = stores
    pg["rows"] = [{"id": "a", "amount": "999", "title": "Аптека"}]
    monkeypatch.setenv("FINANCE_READ", "shadow")
    assert await fr.rows("finance") == KV
    assert await fr.find("finance", "a") == KV[0]
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "finance_read shadow store=finance kv=2 pg=1 differ=2"),
        ("WARNING", "finance_read shadow store=finance key_differs=1"),
    ]


@pytest.mark.asyncio
async def test_shadow_confirms_a_match_at_most_once_an_hour(monkeypatch, stores, caplog):
    _, pg = stores
    now = [1000.0]
    monkeypatch.setattr(fr, "monotonic", lambda: now[0])
    monkeypatch.setenv("FINANCE_READ", "shadow")
    with caplog.at_level(logging.INFO):
        await fr.rows("finance")
        now[0] += fr.CONFIRM_EVERY - 1
        await fr.rows("finance")
        await fr.find("finance", "a")
        assert [r.getMessage() for r in caplog.records] == ["finance_read shadow ok checks=1"]
        now[0] += 1
        await fr.rows("finance")
        assert caplog.records[-1].getMessage() == "finance_read shadow ok checks=3"
        assert len(caplog.records) == 2
        now[0] += fr.CONFIRM_EVERY
        pg["rows"] = []
        await fr.rows("finance")
    assert "differ=2" in caplog.records[-1].getMessage()
    assert len(caplog.records) == 3


def test_shadow_output_reaches_the_console_log():
    """Пульт запускает uvicorn без своей настройки журнала: видно только то, что печатает этот запуск."""
    code = ("import logging.config, uvicorn.config\n"
            "logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)\n"
            "from dashboard.console.studio_team import finance_read as fr\n"
            "fr._report(0, 'finance_read shadow store=%s differ=%d', 'finance', 0)\n"
            "fr._report(3, 'finance_read shadow store=%s differ=%d', 'finance', 3)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True)
    assert "finance_read shadow ok checks=1" in out.stderr
    assert "finance_read shadow store=finance differ=3" in out.stderr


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
