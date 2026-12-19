"""H2: цель hub_call и отчёт прогона дают подсказку helps_with в каталоге того же агента."""
from __future__ import annotations

import pytest
from hub_lazy_support import Hub
from sqlalchemy import select
from vera_shared.agent_runtime.sources import report_sources
from vera_shared.db.models_hub import HubSourceStatRow

pytestmark = pytest.mark.asyncio


def _helps(catalog: dict) -> dict[str, list[str]]:
    return {c["id"]: c["helps_with"] for g in catalog["categories"] for c in g["connectors"]}


async def test_purpose_and_report_reach_catalog_of_the_same_agent_only(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SOURCE_STATS", "on")
    hub = Hub(monkeypatch)
    hub.agents["dsp"].allow = ["vera", "sniffer"]
    await hub.tool("fin", "hub_call", name="vera__finance__balance", purpose="Сколько на Bybit")
    async with sqlite_db() as s:
        row = (await s.execute(select(HubSourceStatRow))).scalar_one()
    assert (row.agent, row.connector, row.purpose, row.calls) == \
        ("finance", "vera/finance", "сколько на bybit", 1)
    await report_sources("finance", "run-1", [{"connector": "vera/finance",
                                               "purpose": "сколько на bybit", "useful": True}])
    fin = (await hub.tool("fin", "hub_catalog"))["result"]["structuredContent"]
    dsp = (await hub.tool("dsp", "hub_catalog"))["result"]["structuredContent"]
    assert _helps(fin)["vera/finance"] == ["сколько на bybit"]
    assert _helps(dsp)["vera/finance"] == []


async def test_hub_call_without_flag_counts_nothing(sqlite_db, monkeypatch):
    monkeypatch.delenv("HUB_SOURCE_STATS", raising=False)
    hub = Hub(monkeypatch)
    await hub.tool("fin", "hub_call", name="vera__finance__balance", purpose="остатки")
    async with sqlite_db() as s:
        assert (await s.execute(select(HubSourceStatRow))).first() is None
