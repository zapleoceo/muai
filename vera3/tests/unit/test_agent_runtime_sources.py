"""H2: подсказки источников — цель вызова, отчёт прогона, helps_with (T1 §18.3 п.3)."""
from __future__ import annotations

import pytest
from sqlalchemy import select, text
from vera_shared.agent_runtime.sources import (
    MAX_ITEMS,
    clean_purpose,
    helps_for,
    note_call,
    report_sources,
    valid_connector,
)
from vera_shared.db.models_hub import HubSourceReportRow, HubSourceStatRow

pytestmark = pytest.mark.asyncio
FIN = {"connector": "vera/finance", "purpose": "Остатки", "useful": True}


async def _stats(db) -> list[tuple]:
    async with db() as s:
        rows = (await s.execute(select(HubSourceStatRow))).scalars().all()
    return sorted((r.agent, r.connector, r.purpose, r.calls, r.useful) for r in rows)


async def test_source_stats_are_off_by_default(sqlite_db, monkeypatch):
    monkeypatch.delenv("HUB_SOURCE_STATS", raising=False)
    assert await report_sources("finance", "run-1", [FIN]) == 0
    await note_call("finance", "vera/finance", "остатки", 10)
    assert await helps_for("finance") == {}
    assert await _stats(sqlite_db) == []


async def test_report_is_idempotent_per_run_and_first_mark_wins(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    assert await report_sources("finance", "run-1", [FIN]) == 1
    assert await report_sources("finance", "run-1", [FIN]) == 0
    assert await report_sources("finance", "run-1", [{**FIN, "useful": False}]) == 0
    assert await _stats(sqlite_db) == [("finance", "vera/finance", "остатки", 0, 1)]
    assert await report_sources("finance", "run-2", [FIN]) == 1
    assert (await _stats(sqlite_db))[0][4] == 2


async def test_helps_with_is_never_shared_between_agents(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    await report_sources("finance", "run-1", [FIN])
    await report_sources("dispatcher", "run-9", [{**FIN, "connector": "personal/telegram",
                                                  "purpose": "кто пишет"}])
    assert await helps_for("finance") == {"vera/finance": ["остатки"]}
    assert await helps_for("dispatcher") == {"personal/telegram": ["кто пишет"]}
    assert await helps_for("codex") == {}


async def test_not_useful_mark_is_kept_but_not_counted(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    assert await report_sources("finance", "run-1", [{**FIN, "useful": False}]) == 1
    assert await helps_for("finance") == {}
    async with sqlite_db() as s:
        assert len((await s.execute(select(HubSourceReportRow))).scalars().all()) == 1


async def test_note_call_counts_calls_and_average(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    await note_call("finance", "vera/finance", "Остатки", 100)
    await note_call("finance", "vera/finance", "остатки", 300)
    await note_call("finance", "vera/finance", "", 300)
    await note_call("finance", "nope", "остатки", 300)
    async with sqlite_db() as s:
        row = (await s.execute(select(HubSourceStatRow))).scalar_one()
    assert (row.calls, row.avg_ms, row.useful) == (2, 200, 0)


async def test_untrusted_report_input_is_filtered(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    bad = [{"connector": "evil/../x", "purpose": "x", "useful": True},
           {"connector": "vera/finance", "purpose": "", "useful": True},
           {"connector": "vera/finance", "purpose": "x", "useful": "yes"}, "junk"]
    assert await report_sources("finance", "run-1", bad) == 0
    assert await report_sources("finance", "bad run id!", [FIN]) == 0
    assert await report_sources("finance", "run-2", "not a list") == 0
    many = [{**FIN, "purpose": f"цель {i}"} for i in range(MAX_ITEMS + 5)]
    assert await report_sources("finance", "run-3", many) == MAX_ITEMS
    assert clean_purpose("  Сверка\x00\nплатежа " + "я" * 100) == ("сверка платежа " + "я" * 100)[:64]
    assert clean_purpose(5) == ""
    assert valid_connector("sim/core") and not valid_connector("vera") and not valid_connector(None)


async def test_missing_table_gives_empty_hint_not_failure(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE hub_source_stats"))
        await s.execute(text("DROP TABLE hub_source_reports"))
        await s.commit()
    assert await helps_for("finance") == {}
    assert await report_sources("finance", "run-1", [FIN]) == 0
    await note_call("finance", "vera/finance", "остатки", 10)
