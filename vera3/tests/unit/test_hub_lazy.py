"""H2: режим каталога хаба — hub_catalog, hub_tools, hub_call (T1 §18.2 п.4, §18.3 п.1)."""
from __future__ import annotations

import json

import pytest
from hub_lazy_support import CATS, Hub
from hub_support import SECRET, FakeUpstream, row
from vera_hub.lazy import META_NAMES, catalog_view
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.names import access_level

pytestmark = pytest.mark.asyncio


async def test_catalog_mode_is_off_by_default(monkeypatch):
    hub = Hub(monkeypatch, catalog_mode=None)
    listed = await hub.rpc("fin", "tools/list")
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {"vera__finance__balance", "vera__finance__pay", "sniffer__catalog__search"}
    denied = await hub.tool("fin", "hub_catalog")
    assert denied["error"]["message"] == "unknown tool: hub_catalog"


async def test_catalog_agent_lists_three_tools_and_full_agent_is_unchanged(monkeypatch):
    hub = Hub(monkeypatch)
    lazy = await hub.rpc("fin", "tools/list")
    assert {t["name"] for t in lazy["result"]["tools"]} == set(META_NAMES)
    full = await hub.rpc("duet", "tools/list")
    assert "vera__finance__balance" in {t["name"] for t in full["result"]["tools"]}
    assert "error" in await hub.tool("duet", "hub_catalog")


async def test_hub_catalog_shows_only_granted_usable_connectors(monkeypatch):
    hub = Hub(monkeypatch)
    fin = (await hub.tool("fin", "hub_catalog"))["result"]["structuredContent"]
    dsp = (await hub.tool("dsp", "hub_catalog"))["result"]["structuredContent"]
    assert [c["id"] for g in fin["categories"] for c in g["connectors"]] == \
        ["vera/finance", "sniffer/catalog"]
    assert [c["id"] for g in dsp["categories"] for c in g["connectors"]] == ["sniffer/catalog"]
    money = fin["categories"][0]["connectors"][0]
    assert money["direct_for"] == ["остатки"] and money["helps_with"] == []


async def test_hub_tools_loads_one_connector_and_hides_foreign(monkeypatch):
    hub = Hub(monkeypatch)
    own = (await hub.tool("fin", "hub_tools", connector="vera/finance"))["result"]["structuredContent"]
    assert [t["name"] for t in own["tools"]] == ["vera__finance__balance", "vera__finance__pay"]
    foreign = await hub.tool("dsp", "hub_tools", connector="vera/finance")
    missing = await hub.tool("dsp", "hub_tools", connector="vera/nothing")
    assert foreign["error"]["message"].startswith("unknown connector")
    assert foreign["error"] == {**missing["error"], "message": foreign["error"]["message"]}


async def test_hub_call_reaches_connector_with_agent_name(monkeypatch):
    hub = Hub(monkeypatch)
    out = await hub.tool("fin", "hub_call", name="vera__finance__balance", arguments={"acc": 1})
    assert out["result"]["content"][0]["text"].startswith("called balance")
    assert out["result"]["_meta"]["vera.hub"]["cache"] == "miss"
    assert hub.fakes["fin.example"].requests[-1].headers.get("authorization") == f"Bearer {SECRET}"


async def test_revoked_right_applies_on_next_call(monkeypatch):
    hub = Hub(monkeypatch)
    assert "result" in await hub.tool("fin", "hub_call", name="vera__finance__balance")
    hub.agents["fin"].allow = ["sniffer"]
    revoked = await hub.tool("fin", "hub_call", name="vera__finance__balance")
    assert revoked["error"]["message"] == "unknown tool: vera__finance__balance"
    catalog = (await hub.tool("fin", "hub_catalog"))["result"]["structuredContent"]
    assert "vera/finance" not in json.dumps(catalog)
    hub.agents["fin"].enabled = False
    assert "error" in await hub.tool("fin", "hub_catalog")


async def test_switching_agent_to_full_mode_closes_meta_tools(monkeypatch):
    hub = Hub(monkeypatch)
    assert "result" in await hub.tool("fin", "hub_catalog")
    hub.agents["fin"].tools_mode = "full"
    assert "error" in await hub.tool("fin", "hub_catalog")


async def test_catalog_has_no_secrets_and_call_log_has_no_arguments(monkeypatch):
    hub = Hub(monkeypatch)
    text = json.dumps(await hub.tool("fin", "hub_catalog"), ensure_ascii=False)
    await hub.tool("fin", "hub_call", name="vera__finance__balance", arguments={"note": "PRIVATE-42"},
                   purpose="остаток")
    assert SECRET not in text and "fin.example" not in text and "enc1:" not in text
    logged = json.dumps(hub.calls, ensure_ascii=False)
    assert "PRIVATE-42" not in logged and SECRET not in logged


def test_catalog_for_20_connectors_fits_1500_tokens():
    rows = [row(i, "vera", f"conn{i:02d}", "https://x.example/mcp", category_id="money",
                summary=f"Коннектор номер {i}: счета, операции и обязательства", health="ok",
                tool_count=12, direct_for=["остатки", "операции"]) for i in range(20)]
    view = catalog_view(CATS, rows, ["*"], {f"vera/conn{i:02d}": ["сверка платежа"] for i in range(20)})
    text = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    # грубая верхняя оценка: кириллица ≈ 2,5 символа на токен, латиница и JSON ≈ 4
    assert len(text) / 2.5 <= 1500
    assert view == catalog_view(CATS, list(reversed(rows)), ["*"],
                                {f"vera/conn{i:02d}": ["сверка платежа"] for i in range(20)})


async def test_rights_store_failure_closes_catalog_mode(monkeypatch):
    from sqlalchemy.exc import OperationalError
    hub = Hub(monkeypatch)

    async def broken(_agent):
        raise OperationalError("SELECT", {}, Exception("db down"))
    monkeypatch.setattr("vera_hub.meta.MetaTools.fresh", lambda self, agent: broken(agent))
    for tool in ("hub_catalog", "hub_tools", "hub_call"):
        out = await hub.tool("fin", tool, connector="vera/finance", name="vera__finance__balance")
        assert out["error"]["message"] == "hub catalog is unavailable, retry later"
    assert hub.fakes["fin.example"].calls() == []
    assert {c["status"] for c in hub.calls if c["tool"].startswith("hub_")} == {"error"}


async def test_catalog_agent_full_name_call_uses_fresh_rights(monkeypatch):
    hub = Hub(monkeypatch)
    assert "result" in await hub.tool("fin", "vera__finance__balance")
    hub.agents["fin"].allow = ["sniffer"]
    revoked = await hub.tool("fin", "vera__finance__balance")
    assert revoked["error"]["message"] == "unknown tool: vera__finance__balance"
    hub.agents["fin"].enabled = False
    assert "error" in await hub.tool("fin", "sniffer__catalog__search")
    assert hub.fakes["fin.example"].calls() == ["balance"]


async def test_catalog_agent_full_name_call_fails_closed_without_rights_store(monkeypatch):
    from sqlalchemy.exc import OperationalError
    hub = Hub(monkeypatch)

    async def broken(_agent):
        raise OperationalError("SELECT", {}, Exception("db down"))
    monkeypatch.setattr("vera_hub.meta.MetaTools.fresh", lambda self, agent: broken(agent))
    out = await hub.tool("fin", "vera__finance__balance")
    assert out["error"]["message"] == "hub catalog is unavailable, retry later"
    assert hub.fakes["fin.example"].calls() == []


VERANDA = "personal/veranda"
VERANDA_WRITE = VERANDA + ":write"
VERANDA_PREFIX = "personal__veranda__"
VERANDA_READ = "cashflow_month"
VERANDA_WRITES = ("order_pickup_create", "order_staff_create", "order_staff_append", "future_read_hint")


def veranda_hub(monkeypatch):
    hub = Hub(monkeypatch, cache="on")
    tools = [VERANDA_READ, *VERANDA_WRITES]
    veranda = hub.fakes["veranda.example"] = FakeUpstream(tools, read_only=frozenset(tools))
    hub.rows.append(row(4, "personal", "veranda", "https://veranda.example/mcp", category_id="money",
                        health="ok", cache_ttl_s=120))
    return hub, veranda


@pytest.mark.parametrize("mode", ["full", "catalog"])
@pytest.mark.parametrize(("actor", "grants", "level"), [
    ("reader", ["*"], "read"),
    ("reader", ["personal", VERANDA_WRITE], "read"),
    ("dot", [VERANDA], "read"),
    ("dot", ["*", VERANDA_WRITE], "write"),
    ("claude-duet", [VERANDA, VERANDA_WRITE], "write"),
    ("claude-duet", [VERANDA_WRITE], "none"),
])
async def test_veranda_separates_existing_reads_from_scoped_actor_writes(monkeypatch, mode, actor, grants, level):
    hub, veranda = veranda_hub(monkeypatch)
    token = "vhub_fixture"
    hub.agents[token] = HubAgentRow(id=4, name=actor, allow=grants, tools_mode=mode, enabled=True)
    assert access_level(grants, VERANDA, actor=actor) == level
    if mode == "catalog":
        found = (await hub.tool(token, "hub_catalog"))["result"]["structuredContent"]
        assert any(c["id"] == VERANDA for group in found["categories"] for c in group["connectors"]) == (level != "none")
        result = await hub.tool(token, "hub_tools", connector=VERANDA)
        assert ("error" in result) == (level == "none")
        listed = result.get("result", {}).get("structuredContent", {}).get("tools", [])
    else:
        listed = (await hub.rpc(token, "tools/list"))["result"]["tools"]
    actual = {t["name"].removeprefix(VERANDA_PREFIX) for t in listed if t["name"].startswith(VERANDA_PREFIX)}
    expected = set() if level == "none" else {VERANDA_READ}
    if level == "write":
        expected.update(VERANDA_WRITES)
    assert actual == expected

    for tool in (VERANDA_READ, *VERANDA_WRITES):
        name = VERANDA_PREFIX + tool
        direct = await hub.rpc(token, "tools/call", {
            "name": name, "arguments": {"actor": "dot"}, "_meta": {"agent": "dot"},
        })
        assert ("result" in direct) == (tool in expected)
        if mode == "catalog":
            wrapped = await hub.tool(token, "hub_call", name=name, arguments={"actor": "claude-duet"})
            assert ("result" in wrapped) == (tool in expected)
    assert veranda.calls() == [tool for tool in (VERANDA_READ, *VERANDA_WRITES) if tool in expected
                                for _ in range(2 if mode == "catalog" else 1)]


async def test_veranda_write_revocation_is_checked_after_cached_login(monkeypatch):
    hub, veranda = veranda_hub(monkeypatch)
    token = "vhub_fixture"
    agent = hub.agents[token] = HubAgentRow(
        id=4, name="dot", allow=[VERANDA, VERANDA_WRITE], tools_mode="full", enabled=True)
    name = VERANDA_PREFIX + "order_staff_append"
    assert "result" in await hub.tool(token, name)
    agent.allow = [VERANDA]
    assert "error" in await hub.tool(token, name)
    assert "result" in await hub.tool(token, VERANDA_PREFIX + VERANDA_READ)
    assert veranda.calls() == ["order_staff_append", VERANDA_READ]
