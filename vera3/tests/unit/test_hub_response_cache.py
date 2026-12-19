"""H2: кеш ответов коннекторов на чтение в хабе (T1 §18.3 п.4, приёмка 3)."""
from __future__ import annotations

from datetime import datetime

import pytest
from hub_lazy_support import Hub
from vera_hub.response_cache import MAX_ENTRY_BYTES, ResponseCache, cache_key, read_only

pytestmark = pytest.mark.asyncio
BALANCE = "vera__finance__balance"


async def _read(hub: Hub, token: str = "fin", **arguments: object) -> dict:
    return await hub.tool(token, "hub_call", name=BALANCE, arguments=arguments)


async def test_response_cache_is_off_by_default(monkeypatch):
    hub = Hub(monkeypatch)
    await _read(hub, acc=1)
    second = await _read(hub, acc=1)
    assert hub.fakes["fin.example"].calls() == ["balance", "balance"]
    assert second["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert "cache_hit" not in {c["status"] for c in hub.calls}


async def test_repeated_read_is_served_from_cache_and_logged(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    hub.rows[0].cache_ttl_s = 60
    first, second = await _read(hub, acc=1), await _read(hub, acc=1)
    assert hub.fakes["fin.example"].calls() == ["balance"]
    assert second["result"]["content"] == first["result"]["content"]
    assert second["result"]["_meta"]["vera.hub"]["cache"] == "hit"
    assert [c["status"] for c in hub.calls if c["tool"] == BALANCE] == ["ok", "cache_hit"]


async def test_cache_is_never_shared_between_agents(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    hub.rows[0].cache_ttl_s = 60
    hub.agents["dsp"].allow = ["vera", "sniffer"]
    await _read(hub, "fin", acc=1)
    other = await _read(hub, "dsp", acc=1)
    assert other["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert hub.fakes["fin.example"].calls() == ["balance", "balance"]


async def test_cache_is_never_shared_between_connectors_or_arguments():
    when = datetime(2026, 12, 19)
    cache = ResponseCache()
    a = cache_key("finance", 1, when, "search", {"q": "x"})
    cache.put(a, 60, {"content": ["one"]}, cache.generation(1))
    assert cache.get(cache_key("finance", 2, when, "search", {"q": "x"})) is None
    assert cache.get(cache_key("finance", 1, when, "search", {"q": "y"})) is None
    assert cache.get(cache_key("finance", 1, datetime(2026, 12, 20), "search", {"q": "x"})) is None
    assert cache.get(cache_key("finance", 1, when, "search", {"q": "x"})) == {"content": ["one"]}


async def test_revoked_right_is_not_served_from_cache(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    hub.rows[0].cache_ttl_s = 60
    await _read(hub, acc=1)
    hub.agents["fin"].allow = ["sniffer"]
    denied = await _read(hub, acc=1)
    assert denied["error"]["message"] == f"unknown tool: {BALANCE}"


async def test_write_drops_connector_cache_for_every_agent(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    hub.rows[0].cache_ttl_s = 60
    await _read(hub, acc=1)
    await hub.tool("fin", "hub_call", name="vera__finance__pay", arguments={"to": 2})
    after = await _read(hub, acc=1)
    assert after["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert hub.fakes["fin.example"].calls() == ["balance", "pay", "balance"]


async def test_write_by_full_mode_agent_also_drops_cache(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    hub.rows[0].cache_ttl_s = 60
    await _read(hub, acc=1)
    await hub.tool("duet", "vera__finance__pay", to=2)
    assert (await _read(hub, acc=1))["result"]["_meta"]["vera.hub"]["cache"] == "miss"


async def test_unannotated_tool_and_zero_ttl_are_not_cached(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    hub.rows[0].cache_ttl_s = 0
    await _read(hub, acc=1)
    await _read(hub, acc=1)
    assert hub.fakes["fin.example"].calls() == ["balance", "balance"]
    assert read_only({"annotations": {"readOnlyHint": True}})
    assert not read_only({"annotations": {"readOnlyHint": "true"}})
    assert not read_only(None)


def test_cache_entry_expires_after_ttl():
    now = [100.0]
    cache = ResponseCache(clock=lambda: now[0])
    key = cache_key("a", 1, None, "t", {})
    cache.put(key, 60, {"content": []}, 0)
    now[0] = 159.9
    assert cache.get(key) is not None
    now[0] = 160.0
    assert cache.get(key) is None


def test_read_started_before_write_is_not_cached():
    cache = ResponseCache()
    key = cache_key("a", 1, None, "t", {})
    generation = cache.generation(1)
    cache.drop_upstream(1)
    assert not cache.put(key, 60, {"content": []}, generation)
    assert cache.get(key) is None


def test_errors_large_answers_and_overflow_are_not_kept():
    cache = ResponseCache(limit=2)
    keys = [cache_key("a", 1, None, "t", {"i": i}) for i in range(3)]
    assert not cache.put(keys[0], 60, {"isError": True}, 0)
    assert not cache.put(keys[0], 60, {"content": "x" * (MAX_ENTRY_BYTES + 1)}, 0)
    for key in keys:
        cache.put(key, 60, {"content": []}, 0)
    assert len(cache) == 2 and cache.get(keys[0]) is None
    assert cache_key("a", 1, None, "t", {"bad": object()}) is None
