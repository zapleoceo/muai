"""Synthetic end-to-end checks of the Instagram binding, grants and Hub dispatch."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from dashboard.console.vera.hub_access_rules import change_access, grant_all
from vera_hub.auth import AgentCtx
from vera_hub.catalog import Catalog
from vera_hub.errors import UpstreamError
from vera_hub.instagram_mcp import PARAMS, InstagramConnector
from vera_hub.meta import MetaTools
from vera_hub.rpc import HubRpc
from vera_hub.upstreams import Registry, Upstream
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub.names import access_level, normalize_allow, tool_allowed
from vera_shared.hub.repo_upstreams import list_upstreams, set_upstream_enabled
from vera_shared.instagram import COMMAND, repo, service

pytestmark = pytest.mark.asyncio
SCOPE = "vera/instagram"
WRITE = SCOPE + ":write"
READS = {"status", "posts", "comments", "dialogs", "messages"}


async def test_register_once_without_changing_grants_other_projects_or_owner_switch(sqlite_db):
    async with sqlite_db() as db:
        db.add(HubAgentRow(id=1, name="probe", token_hash="fake", allow=["vera"]))
        db.add(HubUpstreamRow(project="personal", slug="instagram", title="Another"))
    assert not await repo.ensure_connector()
    other, row = await list_upstreams()
    assert (other.project, other.title) == ("personal", "Another")
    assert (row.project, row.slug, row.auth_kind, row.secret_enc) == ("vera", "instagram", "none", None)
    assert row.command == list(COMMAND) and row.enabled and row.cache_ttl_s == 0
    await set_upstream_enabled("vera", "instagram", False)
    assert "выключен" in await repo.ensure_connector()
    other, saved = await list_upstreams()
    assert saved.id == row.id and not saved.enabled
    async with sqlite_db() as db:
        assert (await db.get(HubAgentRow, 1)).allow == ["vera"]


async def test_existing_configuration_is_not_taken_over(sqlite_db):
    async with sqlite_db() as db:
        db.add(HubUpstreamRow(project="vera", slug="instagram", title="Custom", transport="http"))
    assert "другое подключение" in await repo.ensure_connector()
    row, = await list_upstreams()
    assert row.title == "Custom" and row.transport == "http"


async def test_only_named_grants_with_separate_writes():
    assert grant_all([], [SCOPE]) == []
    for broad in (["*"], ["vera"], ["personal/instagram"]):
        assert access_level(broad, SCOPE) == "none"
        assert not any(tool_allowed(broad, "vera", "instagram", name) for name in PARAMS)
    for level, grant in (("read", SCOPE), ("write", WRITE)):
        entries = normalize_allow(change_access(["*"], SCOPE, level, [SCOPE]))
        assert entries == ["*", grant]
        assert access_level(entries, SCOPE) == level
        assert change_access(entries, SCOPE, "none", [SCOPE]) == ["*"]
    assert not tool_allowed([SCOPE], "vera", "instagram", "future_action")


async def test_registry_fails_closed_on_alias_secret_or_disconnected_account(sqlite_db, monkeypatch):
    await repo.ensure_connector()
    up = Upstream.of((await list_upstreams())[0])
    registry = Registry()
    run = AsyncMock(return_value={"linked": False})
    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr("vera_hub.upstreams.StdioUpstream", Mock(side_effect=AssertionError))
    try:
        assert isinstance(registry._client(up), InstagramConnector)
        for invalid in (replace(up, project="personal"), replace(up, slug="alias"),
                        replace(up, auth_kind="env", auth_header="HUB_SECRET_KEY", secret_enc="fake")):
            with pytest.raises(UpstreamError, match="Invalid Instagram"):
                registry._client(invalid)
        run.assert_not_awaited()
        with pytest.raises(UpstreamError, match="Reconnect Instagram"):
            await registry.call(up, "tools/list", {})
        run.assert_awaited_once_with("status")
    finally:
        await registry.close()


async def test_dispatch_checks_exact_scope_and_rechecks_writes_after_revocation(sqlite_db, monkeypatch):
    await repo.ensure_connector()
    registry = Registry()
    catalog = Catalog(registry)
    reader = AgentCtx(1, "reader", (SCOPE,))
    writer = AgentCtx(2, "writer", (WRITE,))
    rights = AsyncMock(return_value=reader)
    rpc = HubRpc(registry, catalog, MetaTools(registry, catalog, rights=rights))
    monkeypatch.setattr("vera_hub.rpc.record_call", Mock())
    monkeypatch.setattr("vera_hub.rpc.record_source", Mock())
    run = AsyncMock(return_value={"linked": True})
    monkeypatch.setattr(service, "run", run)
    args = {"text": "synthetic", "thread_id": "1"}
    write = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "vera__instagram__send_message", "arguments": args}}
    try:
        assert not await catalog.tools_for(["*", "vera"])
        run.assert_not_awaited()
        assert {t["name"] for t in await catalog.tools_for(reader.allow)} == {
            "vera__instagram__" + name for name in READS
        }
        assert len(await catalog.tools_for(writer.allow)) == len(PARAMS)
        run.reset_mock()
        assert "error" in await rpc.handle(reader, write)
        assert "error" in await rpc.handle(writer, write)
        run.assert_not_awaited()
        rights.return_value = writer
        assert not (await rpc.handle(writer, write))["result"]["isError"]
        run.assert_awaited_once_with("send_message", args)
    finally:
        await registry.close()
