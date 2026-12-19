"""H2: кеш ответов коннекторов на чтение в хабе (T1 §18.3 п.4, приёмка 3)."""
from __future__ import annotations

from datetime import datetime

import pytest
from hub_lazy_support import Hub
from hub_support import FakeUpstream, row
from vera_hub.response_cache import MAX_ENTRY_BYTES, ResponseCache, cache_key, read_only

pytestmark = pytest.mark.asyncio
BALANCE = "aib__ledger__quote"
WRITE = "aib__ledger__order"


def cached_hub(monkeypatch: pytest.MonkeyPatch, cache: str | None = "on", ttl: int = 60) -> Hub:
    """Хаб с проектным коннектором `aib/ledger`: свои и личные коннекторы Веры не кешируются."""
    hub = Hub(monkeypatch, cache=cache)
    hub.fakes["led.example"] = FakeUpstream(["quote", "order"], read_only=frozenset({"quote"}))
    hub.rows.append(row(9, "aib", "ledger", "https://led.example/mcp", health="ok",
                        tool_count=2, cache_ttl_s=ttl))
    for agent in hub.agents.values():
        agent.allow = [*agent.allow, "aib"]
    return hub


async def _read(hub: Hub, token: str = "fin", **arguments: object) -> dict:
    return await hub.tool(token, "hub_call", name=BALANCE, arguments=arguments)


async def test_response_cache_is_off_by_default(monkeypatch):
    hub = cached_hub(monkeypatch, cache=None)
    await _read(hub, acc=1)
    second = await _read(hub, acc=1)
    assert hub.fakes["led.example"].calls() == ["quote", "quote"]
    assert second["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert "cache_hit" not in {c["status"] for c in hub.calls}


async def test_repeated_read_is_served_from_cache_and_logged(monkeypatch):
    hub = cached_hub(monkeypatch)
    first, second = await _read(hub, acc=1), await _read(hub, acc=1)
    assert hub.fakes["led.example"].calls() == ["quote"]
    assert second["result"]["content"] == first["result"]["content"]
    assert second["result"]["_meta"]["vera.hub"]["cache"] == "hit"
    assert [c["status"] for c in hub.calls if c["tool"] == BALANCE] == ["ok", "cache_hit"]


async def test_cache_is_never_shared_between_agents(monkeypatch):
    hub = cached_hub(monkeypatch)
    await _read(hub, "fin", acc=1)
    other = await _read(hub, "dsp", acc=1)
    assert other["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert hub.fakes["led.example"].calls() == ["quote", "quote"]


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
    hub = cached_hub(monkeypatch)
    await _read(hub, acc=1)
    hub.agents["fin"].allow = ["vera", "sniffer"]
    denied = await _read(hub, acc=1)
    assert denied["error"]["message"] == f"unknown tool: {BALANCE}"


async def test_write_drops_connector_cache_for_every_agent(monkeypatch):
    hub = cached_hub(monkeypatch)
    await _read(hub, acc=1)
    await hub.tool("fin", "hub_call", name=WRITE, arguments={"to": 2})
    after = await _read(hub, acc=1)
    assert after["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert hub.fakes["led.example"].calls() == ["quote", "order", "quote"]


async def test_write_by_full_mode_agent_also_drops_cache(monkeypatch):
    hub = cached_hub(monkeypatch)
    await _read(hub, acc=1)
    await hub.tool("duet", WRITE, to=2)
    assert (await _read(hub, acc=1))["result"]["_meta"]["vera.hub"]["cache"] == "miss"


async def test_unannotated_tool_and_zero_ttl_are_not_cached(monkeypatch):
    hub = cached_hub(monkeypatch, ttl=0)
    await _read(hub, acc=1)
    await _read(hub, acc=1)
    assert hub.fakes["led.example"].calls() == ["quote", "quote"]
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


@pytest.mark.parametrize("project", ["vera", "personal"])
async def test_personal_and_veras_own_answers_are_never_cached(monkeypatch, project):
    hub = cached_hub(monkeypatch)
    hub.rows[-1].project = project
    for agent in hub.agents.values():
        agent.allow = [*agent.allow, project]
    name = f"{project}__ledger__quote"
    first = await hub.tool("fin", "hub_call", name=name, arguments={"acc": 1})
    second = await hub.tool("fin", "hub_call", name=name, arguments={"acc": 1})
    assert [r["result"]["_meta"]["vera.hub"]["cache"] for r in (first, second)] == ["miss", "miss"]
    assert hub.fakes["led.example"].calls() == ["quote", "quote"]


async def test_internal_host_answers_are_never_cached(monkeypatch):
    monkeypatch.setenv("HUB_INTERNAL_HOSTS", "led.example")
    hub = cached_hub(monkeypatch)
    await _read(hub, acc=1)
    second = await _read(hub, acc=1)
    assert second["result"]["_meta"]["vera.hub"]["cache"] == "miss"


async def test_hidden_event_cannot_come_from_hub_cache(monkeypatch):
    """Скрытие владельцем действует в памяти Веры (`vera/memory`): её ответы хаб не кеширует,
    поэтому следующий вызов после скрытия всегда идёт в коннектор и видит новое состояние."""
    hub = cached_hub(monkeypatch)
    memory = FakeUpstream(["search"], read_only=frozenset({"search"}))
    hub.fakes["mem.example"] = memory
    hub.rows.append(row(10, "vera", "memory", "https://mem.example/mcp", health="ok",
                        tool_count=1, cache_ttl_s=60))
    await hub.tool("fin", "hub_call", name="vera__memory__search", arguments={"q": "x"})
    hidden_now = await hub.tool("fin", "hub_call", name="vera__memory__search", arguments={"q": "x"})
    assert hidden_now["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert memory.calls() == ["search", "search"]


async def test_revoked_right_invalidates_cached_answer_on_next_call(monkeypatch):
    hub = cached_hub(monkeypatch)
    assert (await _read(hub, acc=1))["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert (await _read(hub, acc=1))["result"]["_meta"]["vera.hub"]["cache"] == "hit"
    hub.agents["fin"].allow = ["vera", "sniffer"]
    assert (await _read(hub, acc=1))["error"]["message"] == f"unknown tool: {BALANCE}"
    hub.agents["fin"].allow = ["vera", "sniffer", "aib"]
    hub.agents["fin"].enabled = False
    assert "error" in await _read(hub, acc=1)
    assert hub.fakes["led.example"].calls() == ["quote"]
