"""H2: режим каталога хаба — hub_catalog, hub_tools, hub_call (T1 §18.2 п.4, §18.3 п.1)."""
from __future__ import annotations

import json

import pytest
from hub_lazy_support import CATS, Hub
from hub_support import SECRET, row
from vera_hub.lazy import META_NAMES, catalog_view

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
